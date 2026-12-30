import hashlib
import json as _json
import math
import secrets
from typing import Annotated, Optional

import pandas as pd
from fastapi import (FastAPI, UploadFile, File, Depends, Query, Header, HTTPException,
                     Request, Response, Body)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse as _ExactJSON, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import (
    Organisation, ActivityRecord, EmissionFactor, ReportingPeriod, CalculationRun,
    MarketInstrument, FxRate, PriceIndex, factor_visible_to,
    organisation_accepts_credentials,
)
from .schemas import (
    CbamGoodBody, ConcludeBody, ConsolidationBody, DeliverabilityLinkBody, UserBody,
    DisposeFindingBody, EngagementBody, EntityBody, EntityCorrectionBody,
    EntityWithdrawalBody, FindingBody,
    HourlyMeterBody,
    CrosswalkRetirementBody, HourlyMeterCorrectionBody, HourlyMeterWithdrawalBody,
    CrosswalkRegistrationBody, CertificateWithdrawalBody,
    Iso140642Body,
    LcaItemBody, MarketInstrumentBody, NatureImpactBody, PactClientBody,
    PactRecipientBody, RegisterVoidBody, ResolveFindingBody, Sb253Body,
    Scope3DeclarationBody, TokenBody,
)
from .services import applicability
from .services import finite as _finite
# Every JSON body, a figure that is not finite included, is served: as null, with why.
from .services.finite import JSONResponse
from .services.report_narrative import (ReportNarrativeJSON as _ReportNarrativeJSON,
                                        narrative_keys as _narrative_keys)
from .services.report_inputs import (DbInt, ReportInputError as _ReportInputError,
                                     ReportInputInvalid as _ReportInputInvalid,
                                     ReportObjectNotFound as _ReportObjectNotFound)
from .services.request_boundary import (Answered as _Answered, body_framed as _body_framed,
                                        boundary_route as _boundary_route,
                                        column_int as _column_int,
                                        refuse_unless_json as _refuse_unless_json)
from .services.ingestion import CoverageWindowRefused, parse_csv
from .services.qa import check_records
from .services.calc import ReportingPeriodError, _parse_iso_date
from .services.dates import canonical_day, reporting_period_bounds
from .services.tenant_ids import NotFoundForThisOrganisation, own as _own_records
from .services.activity_filters import of_category as _of_category
from .services.activity_void import live as _live, refuse_voided as _refuse_voided
from .services.carbon_register import RegisterRefused as _RegisterRefused
from .services.register_numbers import NumberRefused as _NumberRefused
from .services.gwp import SUPPORTED_GWP_SETS, gas_masses_for_factor
from .services.pact_validity import LIST_FOOTPRINTS_CONTRACT
from .services.biogenic import served_pool
from .services.uncertainty import (
    propagate, DEFAULT_CORRELATION, DEFAULT_ITERATIONS,
)
from .reports.summary import RunNotFound, summary
from .reports.framework_guidance import (
    FRAMEWORKS, list_frameworks, with_guidance,
)

app = FastAPI(title="Carbon Footprint MVP", version="0.3.0",
              default_response_class=JSONResponse)

# Browser SPA (frontend/) runs on a different origin in dev; restrict to
# localhost by default, override with ALLOWED_ORIGINS for deployments.
import os as _os

# Structured application logging + request correlation. app/observability.py owns the
# whole concern — configuration, the correlation id, the tenant id — and records the
# matched ROUTE TEMPLATE, never the query string: a number of endpoints still take
# narrative, person-identifying free text as query parameters, and that text must not
# reach a log line. Configured here, before anything in this module can log.
from .observability import (
    REQUEST_ID_HEADER as _REQUEST_ID_HEADER,
    bind_tenant as _bind_tenant,
    configure_logging as _configure_logging,
    install_observability as _install_observability,
)
_configure_logging()

from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=_os.environ.get(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
    # A browser cannot read a response header unless it is exposed. Without this the
    # product's own SPA could not show a user the correlation id to quote in a support
    # report — which is the whole point of returning it.
    expose_headers=[_REQUEST_ID_HEADER],
)

# Per-key API rate limiting — OPT-IN via RATE_LIMIT_PER_MINUTE (absent => pass-through, so
# dev and tests are never throttled). Keyed by X-API-Key, falling back to client IP.
import time as _time
from .ratelimit import configure_from_env as _rl_configure_from_env, get_limiter as _rl_get
_rl_configure_from_env()


@app.middleware("http")
async def _rate_limit_mw(request, call_next):
    limiter = _rl_get()
    if limiter is not None:
        key = request.headers.get("x-api-key") or (
            request.client.host if request.client else "anon")
        allowed, retry_after = limiter.check(key, _time.monotonic())
        if not allowed:
            from .services.pact_host import error as _pact_error, error_code_for
            message = f"rate limit exceeded — retry in {retry_after}s"
            body = (_pact_error(error_code_for(429), message) if _is_pact_path(request)
                    else _error_body(429, message))     # /3 serves the PACT Error object
            return JSONResponse(body, status_code=429,
                                headers={"Retry-After": str(retry_after)})
    return await call_next(request)

# Request logging + correlation, registered LAST of the HTTP middlewares, which makes it
# the OUTERMOST one: it stamps a correlation id onto — and emits one log line for — even
# the 429s and 401s produced by the layers below.
_install_observability(app)

# Schema is managed by alembic (scripts/init_db.py runs `upgrade head` + seeds).
# A create_all here would create unstamped tables and diverge from the migration
# chain, so it was removed deliberately.

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_UPLOAD_ROWS = 50_000
# For the note of a write a run reads: which run is the reader's to know, not the route's.
_RUN_AGAIN = ("compute the run again (POST /calculate/run with its reporting_period_id and "
              "gwp_set)")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Every handler is a plain `def`, which Starlette runs in a worker thread. An `async def`
# handler runs ON the event loop, so its Session queries, pandas and JSON parsing held up
# every other request on the worker: a 40,000-row upload stalled an unrelated GET for 27 s.
# A handler that needs the raw body takes it from one of these instead, which only AWAIT
# the request (tests/test_handlers_off_event_loop.py pins both rules).
async def _request_body(request: Request) -> bytes:
    """The raw request body, read on the loop so the handler can be a plain `def`.

    Listed AFTER the credential in a handler's signature, it is read only once the
    credential has been checked (`_narrative_body`). A body it hands over is JSON by its
    media type, for every route that takes one this way: the PACT host's /3/events checks
    its own, CloudEvents, after its bearer token."""
    body = await request.body()
    if body and not _is_pact_path(request):
        _refuse_unless_json(request)
    return body


async def _request_form(request: Request) -> dict:
    """The submitted form fields, or {} when the body is not a readable form."""
    try:
        return dict(await request.form())
    except Exception:
        return {}


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _secret_matches(given: str, configured: str) -> bool:
    """Whether a header holds a secret this deployment configured, compared in constant
    time as the bytes each one is.

    `hmac.compare_digest` takes two strings only when both are ASCII, and raised
    TypeError otherwise: one byte past 0x7F in X-Admin-Key or X-Registration-Token
    answered 500 where a wrong secret gets 401, and a secret configured past ASCII
    answered 500 to every caller, the right one too. A header value arrives decoded as
    Latin-1, which gives back each byte the client sent; the configured secret is the
    bytes the environment holds, which `os.environ` decoded as UTF-8 (surrogateescape
    restores any it could not). Text no header can carry matches nothing.
    """
    import hmac
    try:
        sent = given.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(sent, configured.encode("utf-8", "surrogateescape"))


def _require_body(body, *fields: str):
    """A narrative body that MUST be present, refused with what to send.

    Declared `Optional` in the signature on purpose: a required Pydantic parameter is
    validated before the handler runs, which would pre-empt the guard above and answer a
    stale client with a bare "Field required" instead of saying where its parameter went.
    """
    if body is None:
        raise HTTPException(
            status_code=422,
            detail="a JSON request body is required, carrying: " + ", ".join(fields))
    return body


def _narrative_body(request: Request, raw: bytes, model):
    """`raw` (from `_request_body`) validated as `model`, or None when no body was sent.

    A body FastAPI parses itself is decoded before any dependency runs, so a malformed
    one was a 422 to a caller with no credential, or one that may not write, instead of
    401 or 403. A handler that takes its body this way checks the credential first.
    Refusals keep FastAPI's: 422 naming the body, and the same content types, which
    `_request_body` has checked."""
    from pydantic import ValidationError
    if not raw:
        return None
    try:
        data = _json.loads(raw)
    except ValueError as exc:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body",),
                                       "msg": f"JSON decode error: {exc}"}])
    if data is None:
        return None
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])}
                                      for e in exc.errors(include_url=False)])


def _documented_body(model) -> dict:
    """`openapi_extra` for a route that reads `model` through `_narrative_body`."""
    return {"requestBody": {"content": {"application/json": {
        "schema": model.model_json_schema()}}}}


def _reject_narrative_query_params(request: Request, *names: str) -> None:
    """Refuse a request still sending a narrative value in the QUERY STRING.

    These parameters moved into the request body. Quietly ignoring a stale client's
    query value would DROP the assurance note or the person's name it carried, and the
    write would report success with the narrative missing — a worse outcome than the
    logging problem being fixed. So it is refused, loudly, naming what to send instead.

    On a GET, "the request body" would be the GET's own, which is never read, so the
    refusal names the POST form of the same path instead (`_post_form`).
    """
    sent = sorted(n for n in names if n in request.query_params)
    if not sent:
        return
    post = _post_form(request)
    _refuse(400,
            "moved to the request body and no longer read from the URL: "
            + ", ".join(sent)
            + ". These carry narrative or person-identifying text, which the production "
              "access log records verbatim — including on requests that fail "
              "authorisation, with no deletion path. "
            + (f"Send them as JSON in the body of {post} instead, with every other "
               "input still in the query string." if post else
               "Resend them as JSON in the request body."),
            moved_parameters=sent,
            remedy=(f"{post} with these keys in the JSON request body" if post
                    else "send these keys in the JSON request body"))


def _post_form(request: Request) -> Optional[str]:
    """The POST form of this GET's path, as "POST <path>": the route that takes in its
    JSON body what the GET cannot carry. None when this is not a GET, or has no such form."""
    if request.method != "GET":
        return None
    template = getattr(request.scope.get("route"), "path_format", None)
    if any(getattr(r, "path_format", None) == template
           and "POST" in (getattr(r, "methods", None) or ()) for r in request.app.routes):
        return f"POST {request.url.path}"
    return None


def _refuse_get_body(request: Request, *names: str) -> None:
    """Refuse a request body sent with a report's GET, which never reads one.

    Told its narrative belongs in a request body, a client could send it in the body of
    the same GET: GET /export/sb253 then answered 200 with the assurance provider dropped
    from the filed CSV. Whether a body came is read from the message framing (RFC 9112
    §6.3: a Content-Length above zero, or any Transfer-Encoding), never from the body.
    `names` are the narrative keys of this report, which its POST form takes. Every other
    route that reads no body refuses one at its boundary (services.request_boundary).
    """
    if not _body_framed(request):
        return
    post, path = _post_form(request), request.url.path
    if names and post:
        _refuse(400, f"GET {path} reads no request body, so the report would have been "
                     f"built without what this one carries. Send {', '.join(names)} as "
                     f"JSON in the body of {post}, with every other input in the query "
                     "string.",
                remedy=f"{post} with these keys in the JSON request body",
                body_keys=list(names))
    _refuse(400, f"GET {path} reads no request body"
                 + ("" if names else ", and this report takes no narrative input")
                 + ". Send the request without one.",
            remedy="send no request body", body_keys=[])


# A route that checks its caller in its handler has the check run first, before anything
# else is decided about the request (services/request_boundary.py: the credential first).
def _pact_bearer_first(request: Request, db: Session = Depends(get_db)) -> None:
    """The PACT host's bearer token, in the host's own words."""
    from .services.pact_host import error, resolve_token
    auth = resolve_token(db, request.headers.get("authorization"))
    if not auth["ok"]:
        raise _Answered(JSONResponse(error(auth["code"], auth["message"]), status_code=401))


def _engagement_reader_first(request: Request, db: Session = Depends(get_db)) -> None:
    """An engagement's reader (`_engagement_for_reader`). An id no engagement can have
    admits no assuror's token, and leaves a live key to hear why the id is refused."""
    engagement_id = _column_int(request.path_params.get("engagement_id"))
    try:
        _engagement_for_reader(db, engagement_id, request.headers.get("x-api-key"),
                               request.headers.get("x-assurance-token"))
    except HTTPException as exc:
        if exc.status_code != 404 or engagement_id is not None:
            raise


def _require_registration_token(given: Optional[str]) -> None:
    """When REGISTRATION_TOKEN is configured, registration requires a matching
    X-Registration-Token (prevents open squatting/abuse)."""
    reg_token = _os.environ.get("REGISTRATION_TOKEN")
    if reg_token and not (given and _secret_matches(given, reg_token)):
        raise HTTPException(status_code=401,
                            detail="registration requires a valid X-Registration-Token")


def _registration_first(request: Request) -> None:
    _require_registration_token(request.headers.get("x-registration-token"))


def _credential_in_handler(methods, path: str):
    """The check a route makes of its caller in its own handler, as a dependency, or None
    where the credential is a dependency already or there is none."""
    if path.startswith("/3/"):
        return _pact_bearer_first
    if "GET" in methods and path in ("/assurance/engagements/{engagement_id}",
                                     "/assurance/engagements/{engagement_id}/lineage"):
        return _engagement_reader_first
    if "POST" in methods and path == "/organisations":
        return _registration_first
    return None


# Every route below is declared with the boundary's route class, which holds each request
# to one set of rules before its handler reads it (services/request_boundary.py).
app.router.route_class = _boundary_route(raw_body=_request_body, form_body=_request_form,
                                         refuses_own_body=_refuse_get_body,
                                         credential_first=_credential_in_handler)


def _page_args(limit=None, offset=None):
    """Normalise and validate a collection window, as a 400 on refusal.

    One gate for every paginated endpoint, so `limit` means the same thing (1..1000,
    never clamped) wherever a caller meets it.
    """
    from .services.pagination import PaginationError, params, validate
    limit, offset = params(limit, offset)
    try:
        validate(limit, offset)
    except PaginationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return limit, offset


_WRITE_METHODS = frozenset(("POST", "PUT", "PATCH", "DELETE"))

# POST routes that only READ, which the write gate in `current_principal` therefore opens
# to a read-only credential. Each is a POST because its input cannot ride in a URL: a
# report's narrative, which the access log would keep (`services.report_narrative`), a
# chain of hops given as a JSON array, or a document to validate and not store. Matched by
# the matched route's path TEMPLATE, exactly, never by prefix, so `/crosswalks/chain`
# opens nothing under `/crosswalks/own`. A handler on this list must never write: if one
# has to, take it off. tests/test_read_only_posts.py pins the list and checks at the
# database that none of them writes.
_READ_ONLY_POST_ROUTES = frozenset((
    "/reports/sb253", "/reports/iso_14064_2",
    "/export/{framework_key}", "/compliance/{framework_key}",
    "/crosswalks/chain",
    "/pact/validate", "/bills/validate", "/sbti_v2/scope2_conformance",
))


# True if an expiry has passed or cannot be read (FAILS CLOSED). Moved to services.calc
# unchanged so the assuror's engagement token (`services.assurance.assuror_access`) is
# judged by the same comparison as an API token, without importing this module.
#
# `services/pact_host.py:159` compares expiry strings directly and is correct to, because
# the same `_iso()` helper writes both sides there. API-token and assuror expiries can
# also reach the row from a fixture, a migration or an operator, so they are parsed.
from .services.calc import credential_expired as _token_expired  # noqa: E402


class Principal:
    """WHO is making this request, not merely which tenant it belongs to.

    One credential header, `X-API-Key`, now carries either of two things:

      * the ORGANISATION key (`organisations.api_key_hash`) — the only credential that
        existed before, kept working exactly as it was and treated as the tenant acting
        on its own behalf, with full scope. Every existing client keeps working.
      * an API TOKEN (`api_tokens.token_hash`) — scoped, expiring and revocable, and
        optionally attached to a named `User`.

    Resolving the token kind first and the org key second matters: the token table is the
    one with an expiry and a revocation, so a credential that appears in both is treated
    as the narrower one.
    """

    __slots__ = ("org", "user", "scopes", "source", "token_id")

    def __init__(self, org, user, scopes, source, token_id=None):
        self.org, self.user, self.scopes = org, user, scopes
        self.source, self.token_id = source, token_id

    @property
    def may_write(self) -> bool:
        """An AUDITOR never writes, whatever scope the token claims.

        Role and scope are deliberately both consulted, and the role wins. A token is a
        credential the tenant hands out and can get wrong; the role is what the tenant
        said the person IS. If an admin issues a `write` token to an auditor account by
        mistake, the mistake should not become write access to a filed inventory.
        """
        if self.user is not None and self.user.role == "auditor":
            return False
        return self.scopes in ("write", "admin")

    @property
    def may_administer(self) -> bool:
        """Manage users and tokens (`require_tenant_admin`). Needs an admin scope, and,
        when the credential belongs to a named user, an owner or admin role.

        A credential with NO user has no role to consult, so its scope alone decides: the
        organisation key, and a user-less admin-scope token issued to a firm or a machine
        integration (a CI job, a consultancy), both administer the tenant. That is
        deliberate, so no existing integration loses a capability. Such a token is still
        never the tenant's OWNER: see `may_act_as_owner`.
        """
        if self.user is not None and self.user.role not in ("owner", "admin"):
            return False
        return self.scopes == "admin"

    @property
    def may_act_as_owner(self) -> bool:
        """Act as the tenant's owner (`require_tenant_owner`): delete the tenant, rotate
        or revoke its key, and create, change, lock out or impersonate an owner.

        Two credentials, and nothing else. A user whose ROLE is owner, holding an
        ADMIN-scope token. And the organisation key: the tenant's root credential, which
        creates the first owner and which the engagement reader has always called
        "X-API-Key (owner)". Not an admin: `models.User` reserves deleting the tenant to
        the owner, and an admin who could create an owner, mint its token, or suspend the
        real one could take the tenant. Not a user-less token, whatever its scope: it has
        no role to be an owner by.
        """
        if self.source == "org_key":
            return True
        return (self.user is not None and self.user.role == "owner"
                and self.scopes == "admin")

    @property
    def actor(self) -> str:
        """How this principal should appear in an audit trail."""
        if self.user is not None:
            return f"user:{self.user.email}"
        if self.source == "token":
            return f"token:{self.token_id}"
        return "org_key"


def _resolve_principal(x_api_key: Optional[str], db: Session) -> Principal:
    """The ONE place a credential becomes a principal. See `current_org`."""
    from .models import ApiToken, User as _User
    from .services.calc import _utcnow_iso

    if not x_api_key:
        raise HTTPException(status_code=401,
                            detail="missing API key — send it in the X-API-Key header")
    hashed = _hash_key(x_api_key)

    tok = db.query(ApiToken).filter(ApiToken.token_hash == hashed).first()
    if tok is not None:
        # Revoked and expired are both 401 and both say which, because a client that
        # cannot tell them apart cannot tell "ask for a new token" from "you were cut
        # off". Neither message reveals anything the holder of the token did not have.
        if tok.revoked_at:
            raise HTTPException(status_code=401, detail="this API token was revoked")
        if _token_expired(tok.expires_at):
            raise HTTPException(
                status_code=401,
                detail=f"this API token expired at {tok.expires_at} — request a new one")
        org = db.get(Organisation, tok.organisation_id)
        if not organisation_accepts_credentials(org):
            raise HTTPException(status_code=401,
                                detail="the organisation this token belongs to is revoked")
        user = db.get(_User, tok.user_id) if tok.user_id else None
        # A suspended user's tokens stop working. This is the LEAVER path: suspend the
        # person, and every credential they hold dies with the account, without rotating
        # the tenant's own key for everybody else.
        if user is not None and user.status != "active":
            raise HTTPException(status_code=401,
                                detail="the user this token belongs to is suspended")
        _bind_tenant(org.id)
        # STAMPED ONCE A DAY, not once a request. The column was declared and served by
        # GET /tokens while nothing ever wrote it, so a token used continuously read
        # `last_used_at: null` — indistinguishable from one never used, on the very
        # surface an admin uses to decide what to revoke. A field that always answers
        # "never" is the same defect class as an unattributed audit event.
        #
        # Writing on every authentication would turn every authenticated GET into a
        # database write, which is why day-granularity is enough: the question is "is
        # this credential still in use", not "when exactly".
        _today = _utcnow_iso()[:10]
        if (tok.last_used_at or "")[:10] != _today:
            tok.last_used_at = _utcnow_iso()
            db.commit()
        return Principal(org, user, tok.scopes, "token", tok.id)

    org = db.query(Organisation).filter(
        Organisation.api_key_hash == hashed).first()
    if not organisation_accepts_credentials(org):
        raise HTTPException(status_code=401, detail="invalid or revoked API key")
    _bind_tenant(org.id)
    # The organisation key is the tenant acting as itself: full scope, no named user.
    # It is NOT deprecated — it is how a tenant bootstraps its first admin user, and how
    # a machine integration that predates tokens keeps working.
    return Principal(org, None, "admin", "org_key")


def current_principal(request: Request,
                      x_api_key: Optional[str] = Header(None),
                      db: Session = Depends(get_db)) -> Principal:
    """The principal behind this request, with write access enforced centrally.

    ENFORCEMENT LIVES HERE, ON PURPOSE, and this is the whole reason the change is small.
    `current_org` is already the dependency on 114 of this application's routes, so
    deciding write access from the REQUEST METHOD at this one point covers every one of
    them — including routes written after this, which depend on it without being told to.
    The alternative, a `require_write` added to each handler, is 114 edits and a 115th
    route that forgets. Same doctrine as `models.factor_visible_to()`: one definition,
    every path.

    A read-only principal reaching a write method is 403, not 401: the credential worked,
    and it is the action that was refused. A client must be able to tell "sign in again"
    from "you may not do this".

    The one exception is a POST that only reads, named by route template in
    `_READ_ONLY_POST_ROUTES`. Refused by method, an auditor could not obtain an SB 253
    report naming its assurance provider at all, because the GET refuses the name in the
    URL and the POST form was a "write".
    """
    principal = _resolve_principal(x_api_key, db)
    route = request.scope.get("route")
    reads = (request.method == "POST"
             and getattr(route, "path_format", None) in _READ_ONLY_POST_ROUTES)
    if request.method in _WRITE_METHODS and not principal.may_write and not reads:
        raise HTTPException(
            status_code=403,
            detail=(f"this credential is read-only (scope '{principal.scopes}'"
                    + (f", role '{principal.user.role}'" if principal.user else "")
                    + f") — {request.method} requires write access"))
    return principal


def current_org(request: Request,
                x_api_key: Optional[str] = Header(None),
                db: Session = Depends(get_db)) -> Organisation:
    """Resolve the calling organisation — the ONLY way any org-scoped endpoint
    identifies a tenant (org names are not credentials). A revoked key is rejected even
    though its hash still matches.

    Now a thin wrapper over `current_principal`, so the 114 routes that depend on it gain
    token authentication and read-only enforcement without being edited. It still returns
    an `Organisation`, so no handler's body changes. A handler that needs to know WHO
    acted — to attribute an audit event, say — depends on `current_principal` instead.

    A MISSING key is 401, not 422. Declared as `Header(...)` it was request-validation's
    problem, so omitting the header entirely produced a 422 with an array-shaped body
    while a WRONG key produced a 401 with a string — the same failure, unauthenticated,
    reported two different ways. A client could not write one branch for "your
    credential did not work".
    """
    return current_principal(request, x_api_key, db).org


def require_tenant_admin(principal: Principal = Depends(current_principal)) -> Principal:
    """For tenant administration: an owner or admin, not merely a write credential.

    It guards users and tokens, assurance access grants, PACT partners with their
    delivery endpoints and outbox, and retention. Its 403 says so in short; it used to
    say "managing users and tokens", which was wrong on every other route it guards. What
    only the OWNER may do (the organisation key, deletion, and any act on an owner or an
    owner's token) is `require_tenant_owner`'s.

    Distinct from `require_admin`, which is the PLATFORM operator's credential for global
    reference data. This one is about authority inside one tenant.

    THE RULE FOR WHAT TAKES THIS GATE. `current_org` decides only READ vs WRITE, so a
    member's write token reaches every route that depends on it. Two kinds of route must
    not: one whose RESPONSE carries a credential (the org key, an API token, the assuror's
    engagement token, a PACT partner's client secret), because handing a member a
    credential is handing them whatever that credential can do; and one that decides who
    else may act (users, tokens, partners, where a partner's events go). `models.User`
    promises a member only "read and write inventory data".
    """
    if not principal.may_administer:
        raise HTTPException(
            status_code=403,
            detail="tenant administration (users, tokens, access grants, PACT partners, "
                   "retention) requires an owner or admin credential")
    return principal


def _refuse_unless_owner(principal: Principal, action: str) -> None:
    """403 unless `principal.may_act_as_owner`, naming the action refused.

    The refusal says what THIS credential may still do, and only what it may: a
    credential that administers the tenant (`may_administer`) is told it can still manage
    every user and token that is not an owner's. It used to tell every credential it
    refused that "an admin, or a token with no user, may manage every other user and
    token", and a user-less write token, or an admin's write token, had its next request
    to manage anyone refused by `require_tenant_admin`.
    """
    if principal.may_act_as_owner:
        return
    detail = (f"{action} is reserved to the tenant's owner: an owner's admin-scope token, "
              "or the organisation key.")
    if principal.may_administer:
        detail += (" This credential may still manage every user and token that is not "
                   "an owner's.")
    raise HTTPException(status_code=403, detail=detail)


def require_tenant_owner(action: str):
    """The dependency for a route only the tenant's OWNER may call
    (`Principal.may_act_as_owner`); `action` names what the route does, in its 403.

    `models.User` reserves deleting the tenant to the owner, and the route said so, while
    `require_tenant_admin` admitted an admin too: an admin deleted the tenant, and could
    take it instead by creating an owner, minting that owner a token, suspending the real
    owner and rotating the organisation key. So this guards the routes that act on the
    tenant as a whole (deletion, and rotating or revoking the organisation key, which
    hands over or kills the tenant's root credential). The routes that act on one user
    or token stay `require_tenant_admin` and refuse in the handler only when the user,
    or the token's holder, is an owner (`_refuse_unless_owner`).

    A dependency rather than a check in the handler, so the owner is decided before the
    route validates its own parameters or reads any state. One factory rather than one
    shared function, so each route's refusal names its own action: the three shared one
    that named all three, and refused a rotation for "deleting the organisation".
    """
    def owner_gate(principal: Principal = Depends(current_principal)) -> Principal:
        _refuse_unless_owner(principal, action)
        return principal
    return owner_gate


# --- ONE error envelope, for every error this API returns --------------------
#
# `detail` was polymorphic: a STRING for everything a handler raised, and an ARRAY OF
# OBJECTS for anything FastAPI's own request validation rejected. A client could not read
# it without first testing its type, so clients that did not test rendered
# "[object Object]" to their users, and clients that did had to carry two parsers for one
# field.
#
# `detail` is now ALWAYS a string. Its MESSAGE CONTENT is unchanged for everything the
# handlers raise — the frontend surfaces it verbatim (frontend/src/api.ts) — and the
# structured material that used to displace it moves beside it, under `error.fields`,
# where a client can reach it without the shape of `detail` depending on which layer did
# the refusing.

_ERROR_CODES = {400: "bad_request", 401: "unauthenticated", 403: "forbidden",
                404: "not_found", 405: "method_not_allowed", 409: "conflict",
                413: "payload_too_large", 415: "unsupported_media_type",
                422: "validation_error", 429: "rate_limited",
                500: "internal_error", 503: "unavailable"}


def _error_body(status: int, message: str, code: Optional[str] = None,
                fields: Optional[list] = None, context=None) -> dict:
    """The one body shape. `detail` for humans and for the existing clients that read
    it; `error` for a machine that wants the status, a stable code, the offending fields
    and — on a refusal that has something to say — the structure behind it."""
    err = {"status": status, "code": code or _ERROR_CODES.get(status, "error"),
           "message": message}
    if fields is not None:
        err["fields"] = fields
    if context is not None:
        err["context"] = context
    return {"detail": message, "error": err}


def _refuse(status: int, message: str, **context):
    """Raise a refusal that says why AND carries what the caller needs to act on it.

    A refusal in this codebase names what blocks it — which filed runs froze the row you
    tried to delete, which instrument your submission duplicates — because the caller
    cannot do anything with "no". That structure survives into `error.context` verbatim,
    while `detail` stays the human sentence.

    `detail` is deliberately NOT the object. Making it one would give the field a third
    shape and force every existing client, the frontend included, to reach through
    `detail["message"]` — a worse break than the two-shaped `detail` this replaced. A
    client reads `detail` to show a person; it reads `error.context` to branch on.
    """
    raise HTTPException(status_code=status, detail={"message": message, **context})


def _refuse_too_long(name: str, stored: str, *limit, read_as: str = "") -> None:
    """400 for text longer than the index over its column holds (crosswalk_chain.too_long,
    MAX_INDEXED_CHARS unless `limit` is given): PostgreSQL refused the insert, a 500."""
    from .services.crosswalk_chain import too_long
    problem = too_long(name, stored, *limit, read_as=read_as)
    if problem:
        raise HTTPException(status_code=400, detail=problem)


def _detail_parts(detail):
    """(human string, structured context or None) from whatever a handler raised."""
    if isinstance(detail, str):
        return detail, None
    if isinstance(detail, dict):
        msg = detail.get("message")
        if not isinstance(msg, str):
            msg = _json.dumps(detail, default=str, sort_keys=True)
        return msg, detail
    if isinstance(detail, (list, tuple)):
        return _json.dumps(detail, default=str), list(detail)
    return str(detail), None


def _is_pact_path(request: Request) -> bool:
    """The PACT host routes (/3/...) serve a SPEC-DEFINED error object, {code, message},
    which a conformance runner parses. It is not ours to re-shape, so those paths keep
    it — including when the refusal comes from request validation rather than the
    handler, which previously leaked FastAPI's 422 array into a PACT response."""
    return request.url.path.startswith("/3/")


@app.exception_handler(RequestValidationError)
async def _on_validation_error(request: Request, exc: RequestValidationError):
    fields = []
    for e in exc.errors():
        loc = list(e.get("loc") or [])
        fields.append({
            "location": str(loc[0]) if loc else "request",
            "name": ".".join(str(x) for x in loc[1:]) or None,
            "message": str(e.get("msg", "")),
            "type": str(e.get("type", "")),
        })
    message = "; ".join(f"{f['name'] or f['location']}: {f['message']}"
                        for f in fields) or "invalid request"
    if _is_pact_path(request):
        from .services.pact_host import error as _pact_error
        return JSONResponse(_pact_error("BadRequest", message), status_code=400)
    return JSONResponse(_error_body(422, message, fields=fields), status_code=422)


@app.exception_handler(StarletteHTTPException)
async def _on_http_exception(request: Request, exc: StarletteHTTPException):
    # A structured refusal keeps its structure. Flattening it to a string here would
    # lose exactly what the caller needs on the one path this codebase least wants to
    # lose information on — see _refuse.
    message, context = _detail_parts(exc.detail)
    if _is_pact_path(request):
        from .services.pact_host import error as _pact_error, error_code_for
        return JSONResponse(_pact_error(error_code_for(exc.status_code), message),
                            status_code=exc.status_code,
                            headers=getattr(exc, "headers", None))
    return JSONResponse(_error_body(exc.status_code, message, context=context),
                        status_code=exc.status_code,
                        headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def _on_unhandled(request: Request, exc: Exception):
    # What nothing caught: observability's answer (Starlette's body, the correlation id),
    # but on /3 the PACT Error object, as every refusal there. It is raised on regardless.
    from .observability import unhandled_exception_handler
    answer = await unhandled_exception_handler(request, exc)
    if not _is_pact_path(request):
        return answer
    from .services.pact_host import error as _pact_error
    rid = answer.headers.get(_REQUEST_ID_HEADER)
    return JSONResponse(_pact_error("InternalError", "internal error"), status_code=500,
                        headers={_REQUEST_ID_HEADER: rid} if rid else None)


@app.exception_handler(RunNotFound)
async def _on_run_not_found(request: Request, exc: RunNotFound):
    # Raised by the shared run resolver behind every report that takes a `run_id`, so
    # each of them answers another tenant's run — and one that exists nowhere — with the
    # one 404 `/runs/{id}/lineage` gives, instead of a 200 saying no run exists.
    return await _on_http_exception(
        request, StarletteHTTPException(status_code=404,
                                        detail="run not found for this organisation"))


# A report's refusals, raised by its one renderer (`reports.export.BUILDERS`), answered
# alike on `/reports/<key>`, `/export/<key>` and `/compliance/<key>`.
@app.exception_handler(_ReportInputInvalid)
async def _on_report_input_invalid(request: Request, exc: _ReportInputInvalid):
    return await _on_validation_error(request, RequestValidationError(exc.errors))


@app.exception_handler(_ReportInputError)
async def _on_report_input_error(request: Request, exc: _ReportInputError):
    return await _on_http_exception(
        request, StarletteHTTPException(status_code=400, detail=str(exc)))


@app.exception_handler(_ReportObjectNotFound)
async def _on_report_object_not_found(request: Request, exc: _ReportObjectNotFound):
    return await _on_http_exception(
        request, StarletteHTTPException(status_code=404, detail=str(exc)))


@app.exception_handler(_finite.NotFinite)     # a write's number out of range, named
async def _on_not_finite(request: Request, exc: _finite.NotFinite):
    return await _on_http_exception(request, StarletteHTTPException(400, detail=str(exc)))


def _report(key: str, db: Session, org: Organisation, **inputs) -> dict:
    """The report `key` for this route's parsed inputs, from the one renderer that also
    serves its export and its checklist: those two read the same query string with this
    route's own declaration (`services.report_inputs.read_inputs`)."""
    from .reports.export import render
    return render(key, db, org.id, inputs)


@app.exception_handler(_Answered)        # a route's own credential check, run first
async def _on_answered(request: Request, exc: _Answered):
    return exc.response


@app.exception_handler(NotFoundForThisOrganisation)    # services.tenant_ids, before a write
async def _on_not_found_for_this_organisation(request: Request, exc: LookupError):
    return await _on_http_exception(request, StarletteHTTPException(404, detail=str(exc)))


@app.exception_handler(_RegisterRefused)                # services.carbon_register
async def _on_register_refused(request: Request, exc: _RegisterRefused):
    detail = {"message": exc.detail, **exc.context} if exc.context else exc.detail
    return await _on_http_exception(request, StarletteHTTPException(exc.status, detail=detail))


@app.exception_handler(_NumberRefused)                  # services.register_numbers
async def _on_number_refused(request: Request, exc: _NumberRefused):
    return await _on_http_exception(request, StarletteHTTPException(400, detail=str(exc)))


@app.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    """Liveness + DB readiness for load balancers / orchestrators.

    A trivial `SELECT 1` proves the connection pool can actually reach the database, not just
    that the process is up. Returns 503 (not 200) when the DB is unreachable so a deploy
    target stops routing to a broken instance. Unauthenticated by design — no tenant data.
    """
    from sqlalchemy import text
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    return JSONResponse(
        {"status": "ok" if db_ok else "degraded", "database": db_ok, "version": app.version},
        status_code=200 if db_ok else 503)


def _fx_rates(db: Session, as_of_year: Optional[int] = None) -> dict:
    """{(base, quote): (rate, year)} from the append-only FX reference table.

    Applicability thresholds are stated in the regime's own currency. Without a rate the
    comparison is not approximated — it is refused (see applicability._convert), because a
    EUR threshold silently tested against a GBP turnover is simply a wrong legal answer.

    The rate is picked for the year the FINANCIALS describe, not the newest row on file:
    converting 2026 turnover at a 2021 rate can flip a definite verdict, and the rate year
    is returned so the answer can say which one it used.
    """
    from .models import FxRate
    best: dict = {}
    # Append-only table: corrections INSERT a new row, so a later id for the same year
    # supersedes. Among years, prefer the one closest to (and not after) as_of_year.
    for r in db.query(FxRate).order_by(FxRate.id).all():
        key = (r.base_currency.upper(), r.quote_currency.upper())
        prev = best.get(key)
        if prev is None:
            best[key] = (r.rate, r.year); continue
        if as_of_year is None:
            if r.year >= prev[1]:
                best[key] = (r.rate, r.year)
            continue
        # closest at-or-before as_of_year, else the earliest available after it
        def score(y):
            return (0, as_of_year - y) if y <= as_of_year else (1, y - as_of_year)
        if score(r.year) <= score(prev[1]):
            best[key] = (r.rate, r.year)
    return best


def _check_sector(sector: Optional[str]) -> None:
    """An unrecognised sector is rejected, not stored. A free-text sector would be
    silently dropped by the relevance prior — the org would believe it had declared a
    sector while no sector challenge ever ran against its Scope 3 screening."""
    from .services import sectors
    if sector is not None and not sectors.is_valid(sector):
        raise HTTPException(
            status_code=400,
            detail=f"unknown sector {sector!r} — choose one of "
                   f"{', '.join(sorted(sectors.SECTORS))} (see GET /sectors)")


@app.get("/applicability")
def get_applicability(org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """Which disclosure regimes COMPEL a filing from this entity, and which merely apply.

    Indicative only. Every test that was applied is returned with its citation and the
    distance from the threshold, so the answer can be checked rather than trusted. An
    input the entity has not supplied yields 'cannot determine' — never 'not required'.
    """
    from .services.applicability_rules import RULES
    from .services.calc import _parse_iso_date
    d = _parse_iso_date(org.financials_as_of or "")
    return JSONResponse(applicability.evaluate(
        org, RULES, rates=_fx_rates(db, d.year if d else None)))


@app.get("/applicability/vocabulary")
def get_applicability_vocabulary():
    """Jurisdiction and listing-market codes accepted by POST /organisations/profile."""
    return {"jurisdictions": applicability.JURISDICTIONS,
            "listing_markets": applicability.LISTING_MARKETS}


@app.get("/sectors")
def list_sectors():
    """The sector taxonomy, with the Scope 3 categories each sector must defend excluding.

    Open (no key): this is reference data a caller needs BEFORE registering.
    """
    from .services import sectors
    return {
        "sectors": sectors.catalogue(),
        "what_sector_does": [
            "Routes the Scope 3 relevance challenge: excluding a category that dominates "
            "in your sector requires evidence specific to your entity (GHGP Scope 3 Ch.6 "
            "makes sector guidance a relevance criterion). You can still exclude it — you "
            "just have to say why the sector pattern does not hold for you.",
        ],
        "what_sector_does_not_do": [
            "It does not change any emission figure. Emissions are activity data x "
            "emission factor; no sector multiplier, uplift or estimate is applied to a "
            "measured number anywhere in this platform.",
            "Where a sector DOES key a factor — spend-based EEIO — it is the SUPPLIER's "
            "sector on the transaction, not your own.",
            "It does not decide which disclosure frameworks you must file. That is driven "
            "by size, listing status and jurisdiction, which this platform does not yet "
            "model.",
        ],
    }


@app.post("/organisations/profile")
def update_organisation_profile(
        sector: Optional[str] = None,
        employees: Optional[int] = Query(None, description="average FTE over the year"),
        annual_turnover: Optional[float] = Query(None, description="NET turnover/revenue"),
        balance_sheet_total: Optional[float] = Query(None, description="gross assets"),
        financials_currency: Optional[str] = Query(None, description="ISO 4217, e.g. EUR"),
        financials_as_of: Optional[str] = Query(None, description="ISO date the figures describe"),
        jurisdictions: Optional[str] = Query(
            None, description="comma-separated codes where the entity operates, e.g. EU,UK"),
        listed_markets: Optional[str] = Query(
            None, description="comma-separated markets the entity is listed on; "
                              "pass an empty string to record 'unlisted'"),
        org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Set the entity profile: sector, size, where it operates and whether it is listed.

    Sector routes the Scope 3 relevance challenge (frozen per run). The size, jurisdiction
    and listing fields decide which regimes COMPEL a filing — a live question about the
    entity today, so they are deliberately not frozen onto past runs.

    Every field is optional and only supplied fields are written, so a caller can fill the
    profile in incrementally. An absent field stays absent rather than being reset — and
    an absent field makes an applicability answer 'cannot determine', never 'not required'.
    """
    from .services import sectors
    if sector is not None:
        _check_sector(sector)
        org.sector = sector
    if employees is not None:
        if employees < 0 or employees > 50_000_000:
            raise HTTPException(status_code=400,
                                detail="employees must be between 0 and 50,000,000")
        org.employees = employees
    for name_, val in (("annual_turnover", annual_turnover),
                       ("balance_sheet_total", balance_sheet_total)):
        if val is None:
            continue
        if not math.isfinite(val) or val < 0:
            raise HTTPException(status_code=400,
                                detail=f"{name_} must be a finite number >= 0")
        setattr(org, name_, val)
    if financials_currency is not None:
        from .services.units import _CURRENCIES
        code = financials_currency.strip().upper()
        if code not in _CURRENCIES:
            raise HTTPException(
                status_code=400,
                detail=f"financials_currency must be a known ISO 4217 code "
                       f"({', '.join(sorted(_CURRENCIES))})")
        org.financials_currency = code
    if financials_as_of is not None:
        from .services.calc import _parse_iso_date
        if _parse_iso_date(financials_as_of) is None:
            raise HTTPException(status_code=400,
                                detail="financials_as_of must be an ISO date (YYYY-MM-DD)")
        org.financials_as_of = financials_as_of
    if jurisdictions is not None:
        codes = [c.strip().upper() for c in jurisdictions.split(",") if c.strip()]
        unknown = [c for c in codes if c not in applicability.JURISDICTIONS]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"unknown jurisdiction(s) {unknown} — choose from "
                       f"{', '.join(sorted(applicability.JURISDICTIONS))}")
        org.jurisdictions = _json.dumps(codes)
    if listed_markets is not None:
        markets = [c.strip().upper() for c in listed_markets.split(",") if c.strip()]
        unknown = [c for c in markets if c not in applicability.LISTING_MARKETS]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"unknown market(s) {unknown} — choose from "
                       f"{', '.join(sorted(applicability.LISTING_MARKETS))}")
        org.listed_markets = _json.dumps(markets)

    # A monetary figure with no currency cannot be tested against any threshold, so it is
    # rejected at the boundary rather than silently stored as an untestable number.
    if (org.annual_turnover is not None or org.balance_sheet_total is not None) \
            and not org.financials_currency:
        raise HTTPException(
            status_code=400,
            detail="financials_currency is required when annual_turnover or "
                   "balance_sheet_total is set — a monetary figure with no currency "
                   "cannot be tested against any threshold")

    db.commit(); db.refresh(org)
    return {
        "id": org.id,
        "sector": org.sector,
        "sector_label": sectors.label(org.sector),
        "dominant_scope3_categories": sectors.dominant_categories(org.sector),
        "employees": org.employees,
        "annual_turnover": org.annual_turnover,
        "balance_sheet_total": org.balance_sheet_total,
        "financials_currency": org.financials_currency,
        "financials_as_of": org.financials_as_of,
        "jurisdictions": _json.loads(org.jurisdictions or "[]"),
        "listed_markets": _json.loads(org.listed_markets or "[]"),
        "note": "Existing calculation runs keep the sector frozen at their run time; "
                f"to screen Scope 3 for a new sector, {_RUN_AGAIN}. Size, "
                "jurisdiction and listing apply immediately — see GET /applicability."}


@app.post("/organisations")
def register_organisation(name: str = Query(...), sector: Optional[str] = None,
                          x_registration_token: Optional[str] = Header(None),
                          db: Session = Depends(get_db)):
    """Register an organisation. The API key is returned ONCE — store it safely.

    Gated: if REGISTRATION_TOKEN is configured, registration requires a matching
    X-Registration-Token (prevents open squatting/abuse). Left open only when no
    token is configured (dev)."""
    _require_registration_token(x_registration_token)
    _refuse_too_long("name", name)
    if db.query(Organisation).filter(Organisation.name == name).first():
        raise HTTPException(status_code=409, detail=f"organisation {name!r} already exists")
    _check_sector(sector)
    key = secrets.token_urlsafe(32)
    org = Organisation(name=name, sector=sector, api_key_hash=_hash_key(key))
    db.add(org); db.commit(); db.refresh(org)
    return {"id": org.id, "name": org.name, "api_key": key,
            "note": "Store this key now; it is not retrievable later."}


@app.post("/organisations/rotate_key")
def rotate_api_key(principal: "Principal" = Depends(
                       require_tenant_owner("rotating the organisation key")),
                   db: Session = Depends(get_db)):
    """Rotate the calling org's API key. The old key stops working immediately;
    the new key is returned ONCE.

    THE OWNER, NOT MERELY AN ADMIN. This endpoint RETURNS the organisation key, and
    `_resolve_principal` resolves that key to `Principal(org, None, "admin", "org_key")`
    — scopes 'admin', `may_act_as_owner` True. Gated on `current_org` it was a complete
    privilege escalation: a member-role write token was refused POST /users with 403,
    called this, was handed the org key, and created users with it. Reproduced before
    this fix, and pinned by `test_identity.py::
    test_a_write_token_cannot_obtain_the_organisation_key`. Gated on
    `require_tenant_admin` it was the same escalation one rung up: an admin was handed
    the owner's credential, and cut off an owner who held the old key
    (`test_owner_only_actions.py`).

    ROTATION REPLACES THE ORG KEY AND NOTHING ELSE. Scoped API tokens, the assuror's
    engagement token and PACT partner credentials all keep working across a rotation.
    Rotating is NOT a way to undo `revoke_key` either: while the organisation is revoked
    no credential resolves, this one included, so the call is a 401. The
    `api_key_revoked = False` below therefore never un-revokes anything; by the time a
    credential can reach this route, an operator has already cleared the flag. See
    `models.organisation_accepts_credentials`.
    """
    org = principal.org
    from .services.calc import _utcnow_iso
    new_key = secrets.token_urlsafe(32)
    org.api_key_hash = _hash_key(new_key)
    org.api_key_revoked = False
    org.key_rotated_at = _utcnow_iso()
    db.commit()
    return {"id": org.id, "api_key": new_key,
            "note": "New key — the previous key is now invalid. Store this now."}


@app.post("/organisations/revoke_key")
def revoke_api_key(confirm_org_name: str = Query(...),
                   principal: "Principal" = Depends(
                       require_tenant_owner("revoking the organisation key")),
                   db: Session = Depends(get_db)):
    """Revoke the calling org's API key (self-service kill switch). Requires the
    org name as confirmation; the org's data is retained but its key is disabled
    until an operator restores it and the owner re-issues one via rotate.

    THE OWNER, NOT MERELY AN ADMIN. This locks out every credential of the tenant, the
    owner's included, and the tenant cannot undo it. An admin may not suspend an owner,
    so an admin may not suspend everyone at once either.

    EVERY CREDENTIAL THE TENANT ISSUED STOPS, not only the org key: every scoped API
    token, the assuror's engagement token, and every PACT partner's client credentials
    and bearer tokens. All of them read the flag through one predicate,
    `models.organisation_accepts_credentials`. Before, the assuror token and the PACT
    credentials outlived this call.

    It is a SUSPENSION: nothing is deleted, and each credential checks the flag when it
    is used. An operator who clears the flag brings back every credential that is still
    otherwise valid. The tenant cannot clear it itself, because `rotate_key` needs a
    live owner credential.
    """
    org = principal.org
    if confirm_org_name != org.name:
        raise HTTPException(status_code=400, detail="confirm_org_name does not match")
    org.api_key_revoked = True
    db.commit()
    return {"id": org.id, "revoked": True,
            "note": "Key disabled. Contact an administrator to re-enable access."}


# --- Users and tokens: the joiner-mover-leaver surface -----------------------
#
# Before these, the tenant's whole identity was one shared key. There was no way to give
# a person their own credential, no way to take one away without rotating everybody's,
# and no way to let an auditor read a filed run short of handing over the write key.
#
# `users.email` and `users.name` are the only columns in this schema that identify a
# person BY DESIGN rather than incidentally through free text, so both are reachable in
# the tenant export (GDPR Art. 15 and Art. 20) and neither travels in a query string —
# see `_reject_narrative_query_params` for why that distinction is enforced.

_ROLES = ("owner", "admin", "member", "auditor")
_SCOPES = ("read", "write", "admin")
# A token has to expire. The ceiling is a year because an unbounded credential is the
# defect being fixed; the floor is a day so an operator cannot mint something already
# dead and be puzzled by the 401.
_MAX_TOKEN_DAYS = 365


@app.post("/users")
def create_user(body: UserBody,
                principal: "Principal" = Depends(require_tenant_admin),
                db: Session = Depends(get_db)):
    """Add a named person to the calling organisation.

    The FIRST user is created with the organisation key, which is how a tenant
    bootstraps: the org key is a full-scope principal, so it can mint an owner and then
    never be used again. The org key is deliberately not disabled by doing so — a machine
    integration that predates tokens keeps working, and a tenant that locks itself out of
    its own key has no recovery path.

    Only the owner creates an OWNER (`Principal.may_act_as_owner`). An admin who could,
    could mint that owner a token and then hold everything the owner holds.
    """
    from .models import User as _User
    from .services.calc import _utcnow_iso
    email, name, role = body.email, body.name, body.role
    if len(email) > 320 or (name is not None and len(name) > 200):
        raise HTTPException(status_code=400, detail="email or name is too long")
    if role not in _ROLES:
        raise HTTPException(status_code=400,
                            detail=f"role must be one of {', '.join(_ROLES)}")
    if role == "owner":
        _refuse_unless_owner(principal, "creating an owner")
    email = email.strip().lower()
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise HTTPException(status_code=400, detail="email is not an address")
    if db.query(_User).filter(_User.organisation_id == principal.org.id,
                              _User.email == email).first():
        raise HTTPException(status_code=409,
                            detail=f"{email} is already a user of this organisation")
    from .services.attribution import actor_fields
    u = _User(organisation_id=principal.org.id, email=email, name=name, role=role,
              status="active", created_at=_utcnow_iso())
    # WHO vouched for this identity. The shared key can create a person in one call, and
    # every judgement later recorded as theirs rests on this row.
    u.created_by, u.created_by_user_id = actor_fields(principal)
    db.add(u); db.commit(); db.refresh(u)
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role,
            "status": u.status, "created_at": u.created_at,
            "note": "A user cannot authenticate until a token is issued to them."}


@app.post("/users/{user_id}/status")
def set_user_status(user_id: int, status: str = Query(...),
                    principal: "Principal" = Depends(require_tenant_admin),
                    db: Session = Depends(get_db)):
    """The LEAVER path, and the mover path back.

    Suspension is deliberately not a delete. A departed preparer's name must stay
    attached to the decisions they made, or the audit trail this platform exists to
    produce loses its actor — the same reason `revoked_at` on a token is recorded rather
    than the row removed.

    Suspending a user kills every credential they hold, immediately: `_resolve_principal`
    refuses a token whose user is not active. That is the window revocation exists to
    close, and `services/pact_host.py` records the same lesson — a bearer token already
    issued would otherwise stay valid until it expired.

    Only the owner changes an OWNER's status, either way. An admin who could suspend the
    owner could lock the tenant's owner out of it; the last-owner guard below did not
    stop that, because an admin could first create a second owner of its own.
    """
    from .models import User as _User
    from .services.calc import _utcnow_iso
    if status not in ("active", "suspended"):
        raise HTTPException(status_code=400, detail="status must be active or suspended")
    u = db.query(_User).filter(_User.id == user_id,
                               _User.organisation_id == principal.org.id).first()
    # 404 rather than 403 for another tenant's user id, so the response cannot be used as
    # an existence oracle over the table — same shape as the factor override route.
    if u is None:
        raise HTTPException(status_code=404, detail="no such user")
    if u.role == "owner":
        _refuse_unless_owner(principal, "changing an owner's status")
    if u.role == "owner" and status == "suspended":
        others = db.query(_User).filter(
            _User.organisation_id == principal.org.id, _User.role == "owner",
            _User.status == "active", _User.id != u.id).count()
        if not others:
            raise HTTPException(
                status_code=409,
                detail=("this is the last active owner — promote another owner first, "
                        "or the organisation would have nobody who can manage access"))
    from .models import ApiToken as _Tok
    u.status = status
    u.suspended_at = _utcnow_iso() if status == "suspended" else None
    db.commit()
    live = (db.query(_Tok).filter(_Tok.user_id == u.id,
                                  _Tok.revoked_at.is_(None)).count()
            if status == "suspended" else 0)
    return {"id": u.id, "email": u.email, "status": u.status,
            "suspended_at": u.suspended_at,
            "tokens_disabled": live,
            "note": ("Every token held by a suspended user stops working immediately; "
                     "the rows are kept so the audit trail can still name the actor."
                     if status == "suspended" else "Access restored.")}


@app.post("/tokens")
def issue_token(request: Request,
                body: Optional[TokenBody] = None,
                expires_in_days: int = Query(30, ge=1, le=_MAX_TOKEN_DAYS),
                scopes: str = Query("read"),
                user_id: Optional[int] = Query(None),
                principal: "Principal" = Depends(require_tenant_admin),
                db: Session = Depends(get_db)):
    """Mint a scoped, expiring credential. The secret is returned ONCE.

    THIS IS THE FIX FOR ASSUROR ACCESS. `assurance_engagements.access_token_hash` is a
    bare hash with no scope (it now expires, see `grant_assurance_access`, and can be
    revoked, see `revoke_assurance_access`), so in practice the only way to
    let an auditor read a filed run was to hand over the tenant's write key. A token with
    `scopes=read` and `user_id` pointing at an `auditor` user — or at nobody, for a firm
    rather than a person — replaces that, and can be revoked without disturbing anyone
    else's access.

    `expires_in_days` has no "never" value on purpose. The schema column is NOT NULL and
    carries no sentinel, so an unexpiring credential cannot be expressed at all.

    Only the owner issues a token to an OWNER: whoever mints it holds its secret, and can
    act as the owner with it.

    The `label` travels in the JSON body (`schemas.TokenBody`), never the URL: it usually
    names the holder, a person or a firm, and the access log keeps a URL verbatim. A
    `?label=` is refused with 400 rather than ignored, so nothing is minted unlabelled.
    """
    from .models import ApiToken, User as _User
    from .services.calc import _utcnow_iso
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    _reject_narrative_query_params(request, "label")
    label = _require_body(body, "label").label
    if scopes not in _SCOPES:
        raise HTTPException(status_code=400,
                            detail=f"scopes must be one of {', '.join(_SCOPES)}")
    user = None
    if user_id is not None:
        user = db.query(_User).filter(_User.id == user_id,
                                      _User.organisation_id == principal.org.id).first()
        if user is None:
            raise HTTPException(status_code=404, detail="no such user")
        if user.role == "owner":
            _refuse_unless_owner(principal, "issuing a token to an owner")
        if user.status != "active":
            raise HTTPException(status_code=409,
                                detail="cannot issue a token to a suspended user")
        # Refused rather than silently downgraded. A caller who asked for write access on
        # an auditor account has misunderstood something, and `Principal.may_write` would
        # deny it at request time anyway — better to say so when the token is minted than
        # to hand over a credential that does less than its scope claims.
        if user.role == "auditor" and scopes != "read":
            raise HTTPException(
                status_code=409,
                detail=("an auditor account is read-only, so a write or admin token "
                        "would not work — issue scopes=read, or change the role"))
    secret = secrets.token_urlsafe(32)
    expires = (_dt.now(_tz.utc) + _td(days=expires_in_days)).isoformat()
    from .services.attribution import actor_fields
    tok = ApiToken(organisation_id=principal.org.id, user_id=user.id if user else None,
                   label=label, token_hash=_hash_key(secret), scopes=scopes,
                   expires_at=expires, created_at=_utcnow_iso())
    # WHO minted it. Whoever holds the shared key can mint a token for ANY user and act
    # as them; recording the minter is what lets the evidence pack disclose that.
    tok.issued_by, tok.issued_by_user_id = actor_fields(principal)
    db.add(tok); db.commit(); db.refresh(tok)
    return {"id": tok.id, "api_key": secret, "label": tok.label, "scopes": tok.scopes,
            "expires_at": tok.expires_at,
            "user": {"id": user.id, "email": user.email, "role": user.role} if user else None,
            "note": ("Store this key now; only its hash is kept and it is not "
                     "retrievable later. Send it in the X-API-Key header.")}


# GET /users and GET /tokens are NOT written here. They are registered from the
# `_register_list_endpoints` table below, which applies the organisation filter centrally
# and puts every row through `lifecycle.safe_row` — so `token_hash` is stripped by the
# same one set of names that protects `api_key_hash` and `access_token_hash`. Writing
# them by hand would have been copies 20 and 21 of a helper whose whole purpose is that
# "no list endpoint is given the chance to forget".


@app.post("/tokens/{token_id}/revoke")
def revoke_token(token_id: int,
                 principal: "Principal" = Depends(require_tenant_admin),
                 db: Session = Depends(get_db)):
    """Kill one credential without touching any other.

    Recorded rather than deleted, so the audit trail can still say which credential acted
    before it was revoked. `_resolve_principal` checks `revoked_at` before anything else,
    so the kill is immediate and does not wait for the expiry window.

    Only the owner revokes an OWNER's token, which would otherwise lock the owner out.
    """
    from .models import ApiToken, User as _User
    from .services.calc import _utcnow_iso
    tok = db.query(ApiToken).filter(
        ApiToken.id == token_id,
        ApiToken.organisation_id == principal.org.id).first()
    if tok is None:
        raise HTTPException(status_code=404, detail="no such token")
    holder = db.get(_User, tok.user_id) if tok.user_id is not None else None
    if holder is not None and holder.role == "owner":
        _refuse_unless_owner(principal, "revoking an owner's token")
    already = tok.revoked_at is not None
    if not already:
        tok.revoked_at = _utcnow_iso()
        db.commit()
    return {"id": tok.id, "label": tok.label, "revoked": True,
            "already_revoked": already, "revoked_at": tok.revoked_at}


@app.get("/me")
def who_am_i(principal: "Principal" = Depends(current_principal)):
    """The principal behind this credential: its organisation, what kind of credential it
    is, the person it belongs to (if any), and what it may do.

    A READ, so any valid credential may ask, read-only included. Before this a client
    could learn whether it may write only by writing and reading the refusal. Every
    answer is the `Principal`'s own: `may_write`, `may_administer`, `may_act_as_owner`
    and `actor` are the properties the write gate (`current_principal`), the admin gate
    (`require_tenant_admin`), the owner gate (`require_tenant_owner`) and attribution
    (`attribution.actor_fields`) read, so this cannot disagree with what the next request
    is allowed to do.

    Names no other credential and returns no secret: the token's id, not its value.
    """
    user = principal.user
    return {
        "organisation": {"id": principal.org.id, "name": principal.org.name},
        "credential": {"kind": principal.source, "token_id": principal.token_id},
        "user": ({"id": user.id, "email": user.email, "role": user.role}
                 if user is not None else None),
        "scopes": principal.scopes,
        "may_write": principal.may_write,
        "may_administer": principal.may_administer,
        "may_act_as_owner": principal.may_act_as_owner,
        "actor": principal.actor,
    }


@app.post("/activities/upload_csv")
def upload_activities(file: UploadFile = File(...),
                      principal: "Principal" = Depends(current_principal),
                      db: Session = Depends(get_db)):
    """Upload activity data. CSV: date,category,subcategory,description,quantity,unit,geo
    [,coverage_start,coverage_end].

    `date` and the two window columns are read one row at a time: YYYY-MM-DD (or
    YYYY/MM/DD) first, then day-first (DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY), never
    inferred from the other rows.
    A row with a problem (no date, no unit, a negative quantity, ...) is stored and
    reported under `issues`, never dropped.

    `coverage_start` and `coverage_end` are optional: the CONSUMPTION WINDOW a row
    covers, such as a bill dated 5 January for December's gas. With a window, a
    period-scoped run counts the row in the periods the window overlaps, prorated by
    inclusive calendar days; without one, the row is attributed by `date`. Only these
    two header names are read. A window needs both dates, or neither, with the end on
    or after the start — the rules of POST /activities/coverage_window. A row that
    breaks them is never stored without its window: the file is refused (400), nothing
    in it is stored, and `error.context.refusals` names each such row and why.

    The same file uploaded twice is refused (409), also when the two are in flight at
    once: one stores the file and the other is refused. A file whose every row has been
    voided since (POST /activities/{activity_id}/void) counts nowhere, so it may be sent
    again; one with any row still counted may not. Rows uploaded before windows were
    read were stored without theirs; declare one with POST /activities/coverage_window,
    which takes `activity_ids` to give each row its own.

    A window in the file is the uploader's declaration, so a row that carries one records
    the authenticated principal that uploaded it as its decider (`coverage_window_actor`),
    exactly as POST /activities/coverage_window would.

    A file the reader would misread is refused (400) before a row of it is stored: one
    holding a NUL byte (`error.context.row` names the first row that does), one whose
    header names a column twice (`amount` and `qty` are read as `quantity`, `country` and
    `region` as `geo`), one without the date, category, quantity and unit columns (as a
    semicolon- or tab-delimited file is, read as one column), or one whose first row has
    more cells than the header has columns.

    `mapping` counts the rows of this organisation this upload's mapping pass decided, by
    the status it left them in. A row another writer changed while the pass ran is theirs,
    not counted, and `issues` says how many.
    """
    from .database import lock_organisation
    from .services.csv_identifiers import UploadRefused
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _utcnow_iso
    org = principal.org
    content = file.file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
    try:
        df = parse_csv(content, filename=file.filename)
    except CoverageWindowRefused as exc:
        _refuse(400, str(exc), refused=len(exc.refusals), refusals=exc.refusals[:50])
    except UploadRefused as exc:
        _refuse(400, str(exc), **exc.context)
    except Exception:
        raise HTTPException(status_code=400, detail="unable to parse CSV file")
    if len(df) > MAX_UPLOAD_ROWS:
        raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_UPLOAD_ROWS} rows")
    df, issues = check_records(df)

    # Idempotency: an identical file already ingested for this org would silently
    # double-count every activity in it on a retry/double-click. A voided row is counted
    # by no run, so a file with only those left has nothing to double.
    upload_hash = hashlib.sha256(content).hexdigest()

    def _refuse_if_already_uploaded():
        if db.query(ActivityRecord).filter(
                ActivityRecord.organisation_id == org.id, _live(),
                ActivityRecord.upload_hash == upload_hash).first():
            db.rollback()
            raise HTTPException(status_code=409,
                                detail="this exact file was already uploaded for this organisation")

    _refuse_if_already_uploaded()      # a plain retry is refused before any row is built

    recs = []
    who, now = actor_fields(principal), _utcnow_iso()
    for _, r in df.iterrows():
        recs.append(ActivityRecord(
            organisation_id=org.id,
            date=str(r["date"]),
            category=(r["category"] or "").strip().lower(),
            subcategory=(str(r["subcategory"]) if r["subcategory"] is not None else "").strip(),
            description=r["description"],
            quantity=float(r["quantity"]) if pd.notna(r["quantity"]) else None,
            unit=(r["unit"] or "").strip(),
            geo=(r["geo"] or "GB").strip(),
            source_file=r["source_file"],
            upload_hash=upload_hash,
            # Optional consumption window, already validated by parse_csv: both ISO
            # dates, or both "" — stored NULL, and the record is attributed wholly by
            # `date`, exactly as before.
            coverage_start=r["coverage_start"] or None,
            coverage_end=r["coverage_end"] or None,
            provenance="process",
        ))
        if recs[-1].coverage_start and recs[-1].coverage_end:
            stamp_declaration(recs[-1], "coverage_window", who, now)
    # The check and the insert are one step only under the organisation's lock. A
    # double-click or a client retry has two identical uploads in flight at once, and
    # each passed the check before either committed: the file was stored twice, on two
    # workers and, once this handler left the event loop, on one. The second to take the
    # lock waits for the first to commit, then finds its rows.
    lock_organisation(db, org.id)
    _refuse_if_already_uploaded()
    db.add_all(recs); db.commit()

    # Mapping policy (Gap 6): exact matches bind automatically; coarser matches
    # become suggestions in the review queue; nothing coarse binds silently.
    # needs_review rows are RE-proposed so a later, better catalog entry (e.g. a
    # new exact factor) upgrades or refreshes stale suggestions. Org-wide, so another
    # upload in flight maps the same rows: each is written by compare-and-set.
    from .services.mapping_pass import map_pending, skipped_note
    try:
        done = map_pending(db, org.id)
        db.commit()
    except Exception:
        db.rollback()   # activities stay ingested (unmapped); mapping can be retried
        return JSONResponse(status_code=207, content={
            "records_ingested": len(recs), "organisation_id": org.id,
            "mapping": None, "issues": issues + [
                "automatic mapping failed; activities are ingested but unmapped — retry upload or map via review queue"],
        })

    if done["skipped"]:
        issues = issues + [skipped_note(done["skipped"])]
    return JSONResponse({"records_ingested": len(recs), "organisation_id": org.id,
                         "mapping": done["mapping"], "issues": issues})


# The sample POST /demo/seed loads: a year of a mid-sized UK company across two sites,
# with the series key each energy row declares (services/demo_sample.py).
from .services.demo_sample import SAMPLE_ACTIVITIES as _DEMO_ACTIVITIES  # noqa: E402


@app.post("/demo/seed")
def seed_demo_data(org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """One-click demo: load a small sample activity set (if the org is empty) and run a
    calculation, so every report has data to show. Idempotent — safe to click again.

    Relies on the demo emission-factor catalog (seeded at startup by scripts.init_db); the
    auto-mapper binds each activity to a factor exactly as an upload would.

    All or nothing, in one transaction (services/demo_seed.load_sample_data): a step that
    fails leaves the organisation with none of the sample and no run from it, and the
    answer names the step (500). The sample loads only into a workspace that holds no
    data of its own: any other, or one whose sample year is frozen, is a 409 that says
    what it holds, and a database too busy to take the write in time is a 503.
    """
    from .services.demo_seed import SampleDataNotLoaded, load_sample_data
    try:
        return JSONResponse(load_sample_data(db, org.id, _DEMO_ACTIVITIES))
    except SampleDataNotLoaded as exc:
        _refuse(exc.status, exc.message, **exc.context)


@app.get("/mappings/review")
def list_review_queue(request: Request, limit: Optional[int] = None,
                      offset: Optional[int] = None,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """The activities awaiting a human mapping decision.

    SHAPE CHANGE: was a bare JSON array truncated at 500 rows with NOTHING in the
    response saying it had been truncated — an org with 900 unmapped rows cleared 500 of
    them believing the queue was empty. Now an object carrying `activities` and the
    standard `page` block, so a short page is distinguishable from a finished queue.
    """
    from .services.pagination import next_link_headers, page_block, page_of_query
    limit, offset = _page_args(limit, offset)
    page = page_of_query(db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == org.id, _live(),
        ActivityRecord.mapping_status == "needs_review").order_by(ActivityRecord.id),
        limit, offset)
    out = []
    for a in page["rows"]:
        sf = a.suggested_factor
        out.append({
            "activity_id": a.id, "date": a.date, "category": a.category,
            "subcategory": a.subcategory, "description": a.description,
            "quantity": a.quantity, "unit": a.unit, "geo": a.geo,
            "mapping_basis": a.mapping_basis, "mapping_confidence": a.mapping_confidence,
            "suggested_factor": None if sf is None else {
                "id": sf.id, "source": sf.source, "version": sf.version,
                "category": sf.category, "subcategory": sf.subcategory,
                "geography": sf.geography, "unit": sf.unit, "value": sf.value,
            },
        })
    return JSONResponse({"activities": out, "page": page_block(page, limit, offset)},
                        headers=next_link_headers(request, page))


def _get_own_activity(db: Session, org: Organisation, activity_id: int,
                      to_decide: bool = False) -> ActivityRecord:
    # to_decide: read under the lock the decision's write takes (mapping_pass.read_to_decide),
    # and refused if voided: a binding on it would be journalled and priced by no run
    from .services.mapping_pass import read_to_decide
    a = (read_to_decide(db, org.id, [activity_id]).get(activity_id) if to_decide
         else db.get(ActivityRecord, activity_id))
    if a is None or a.organisation_id != org.id:
        raise HTTPException(status_code=404, detail="activity not found for this organisation")
    if to_decide:
        _refuse_voided(db, org.id, [activity_id])
    return a


def _visible_factor(db: Session, org: Organisation, factor_id: int) -> EmissionFactor:
    """A factor this tenant may bind: platform reference data, or their own.

    Binding is a read of the value: a line item built on a factor carries that
    factor's number into the tenant's own run and lineage. So an id naming another
    tenant's PACT footprint must not resolve here, and must 404 exactly as a
    nonexistent id does — otherwise the response distinguishes "someone else's" from
    "no such row" and becomes an existence oracle over the table.
    """
    f = db.query(EmissionFactor).filter(
        EmissionFactor.id == factor_id, factor_visible_to(org.id)).first()
    if f is None:
        raise HTTPException(status_code=404, detail="emission factor not found")
    return f


def _refuse_a_withdrawn_footprint(db: Session, factor: Optional[EmissionFactor]) -> None:
    """409 when `factor` carries a PACT figure its supplier has since withdrawn
    (services/pact_factor.withdrawn_footprint), naming what replaced it.

    Call it with the binding SET and not yet committed: it flushes, then looks, so the look
    is taken under this transaction's write (`withdrawn_footprint(lock=True)`). A correction
    committing meanwhile is then either seen here, or waits for this commit and has its own
    release see the binding. On refusal the binding is rolled back. (add_lca_item looks
    before it writes: an assessment re-checks every item each time it is computed.)
    """
    from .services.pact_factor import withdrawn_footprint
    db.flush()
    w = withdrawn_footprint(db, factor, lock=True)
    if w is not None:
        db.rollback()
        _refuse(409, w["reason"], **{k: v for k, v in w.items() if k != "reason"})


def _refuse_outside_validity(db: Session, factor: Optional[EmissionFactor], activity) -> None:
    """400 when `factor` carries a PACT footprint that is not valid for the activity's date
    (services/pact_expiry), asked before the write. The dates can move after it (a coverage
    window), which the run's release and its last look catch (services/pact_withdrawal)."""
    from .services.pact_expiry import outside_validity_of
    why = outside_validity_of(db, factor, activity)
    if why is not None:
        _refuse(400, why["reason"], **{k: v for k, v in why.items() if k != "reason"})


@app.post("/mappings/{activity_id}/approve")
def approve_mapping(activity_id: int,
                    principal: "Principal" = Depends(current_principal),
                    db: Session = Depends(get_db)):
    """Accept the engine's suggestion. A HUMAN decision, so it names its actor.

    Depends on `current_principal` rather than `current_org` because this is one of the
    three actions the evidence pack counts as a reviewer decision — the question an
    assuror asks is "who approved this binding, and when", and the second half alone was
    the gap `mapping_audit` used to declare.
    """
    org = principal.org
    a = _get_own_activity(db, org, activity_id, to_decide=True)
    if a.mapping_status != "needs_review":
        raise HTTPException(status_code=400, detail="activity is not awaiting review")
    if a.suggested_factor_id is None:        # in the queue, with nothing to approve
        from .services.pact_withdrawal import nothing_to_approve
        _refuse(400, nothing_to_approve(a), activity_id=a.id, mapping_status=a.mapping_status,
                mapping_basis=a.mapping_basis, suggested_factor_id=None)
    suggested = a.suggested_factor
    _refuse_outside_validity(db, suggested, a)
    from .services.mapping_audit import record as _audit
    from .services.mapping_decision import binding_warnings
    prev_factor, prev_status = a.factor_id, a.mapping_status
    a.factor_id = a.suggested_factor_id
    a.mapping_status = "approved"
    # Suggested while its footprint was Active; approving it now would bind a withdrawn figure.
    _refuse_a_withdrawn_footprint(db, suggested)
    _audit(db, a, "approved", from_factor_id=prev_factor,
           from_status=prev_status, actor=principal.actor,
           actor_user_id=principal.user.id if principal.user else None, commit=False)
    warnings = binding_warnings(db, a)
    db.commit()
    return {"activity_id": a.id, "factor_id": a.factor_id, "mapping_status": a.mapping_status,
            "warnings": warnings}


@app.post("/mappings/{activity_id}/override")
def override_mapping(activity_id: int, factor_id: int = Query(...),
                     principal: "Principal" = Depends(current_principal),
                     db: Session = Depends(get_db)):
    """Bind a factor by hand. The reviewer decision the override log exists for."""
    org = principal.org
    a = _get_own_activity(db, org, activity_id, to_decide=True)
    factor = _visible_factor(db, org, factor_id)
    _refuse_outside_validity(db, factor, a)
    from .services.mapping_audit import record as _audit
    from .services.mapping_decision import binding_warnings, override_basis
    prev_factor, prev_status = a.factor_id, a.mapping_status
    basis = override_basis(a, factor.id)        # read off the binding it replaces
    a.factor_id = factor.id
    a.mapping_status = "overridden"
    a.mapping_confidence = 1.0   # human decision
    a.mapping_basis = basis
    _refuse_a_withdrawn_footprint(db, factor)
    _audit(db, a, "overridden", from_factor_id=prev_factor,
           from_status=prev_status, actor=principal.actor,
           actor_user_id=principal.user.id if principal.user else None, commit=False)
    warnings = binding_warnings(db, a)
    db.commit()
    return {"activity_id": a.id, "factor_id": a.factor_id, "mapping_status": a.mapping_status,
            "warnings": warnings}


@app.post("/reporting_periods")
def create_reporting_period(label: str = Query(...),
                            start_date: Optional[str] = None, end_date: Optional[str] = None,
                            org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db)):
    # Validate dates at the boundary: a malformed start/end silently mis-scopes or
    # zeroes a period-scoped run's footprint (the run still reports "complete"). Stored
    # as the dates read, YYYY-MM-DD, at most two years apart (services/dates.py).
    start_date, end_date = reporting_period_bounds(start_date, end_date)
    # Where label and dates agree, the id tells periods apart: the sample data's year is
    # the first (demo_sample.sample_period). Drawn after the wait, a period made while
    # the sample loads comes after it.
    from .services.demo_sample import wait_for_a_load
    wait_for_a_load(db, org.id)
    period = ReportingPeriod(organisation_id=org.id, label=label,
                             start_date=start_date, end_date=end_date, frozen=False)
    db.add(period); db.commit(); db.refresh(period)
    return {"id": period.id, "organisation_id": org.id, "label": period.label}


@app.post("/reporting_periods/{period_id}/freeze")
def freeze_reporting_period(period_id: int, org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db)):
    period = db.get(ReportingPeriod, period_id)
    if period is None or period.organisation_id != org.id:
        raise HTTPException(status_code=404, detail="reporting period not found for this organisation")
    from .services.restatement import freeze
    return freeze(db, period)


@app.post("/market_instruments")
def create_market_instrument(request: Request, instrument_type: str = Query(...),
                             kg_co2e_per_kwh: float = Query(...),
                             coverage_kwh: Optional[float] = None,
                             gwp_set: str = Query("AR6"),
                             market: Optional[str] = None,
                             start_date: Optional[str] = None,
                             end_date: Optional[str] = None,
                             body: Optional[MarketInstrumentBody] = None,
                             org: Organisation = Depends(current_org),
                             db: Session = Depends(get_db)):
    from sqlalchemy.exc import IntegrityError
    _reject_narrative_query_params(request, "description")
    description = body.description if body else None
    allowed = {"supplier_specific", "ppa", "rec", "residual_mix"}
    contractual = {"supplier_specific", "ppa", "rec"}
    if instrument_type not in allowed:
        raise HTTPException(status_code=400, detail=f"instrument_type must be one of {sorted(allowed)}")
    gwp_set = (gwp_set or "").strip().upper()
    if gwp_set not in SUPPORTED_GWP_SETS:
        raise HTTPException(status_code=400,
                            detail=f"gwp_set must be one of {list(SUPPORTED_GWP_SETS)}")
    # Finiteness BEFORE any write: inf/nan would poison every future market total.
    if not math.isfinite(kg_co2e_per_kwh) or kg_co2e_per_kwh < 0:
        raise HTTPException(status_code=400, detail="kg_co2e_per_kwh must be a finite number >= 0")
    if coverage_kwh is not None and (not math.isfinite(coverage_kwh) or coverage_kwh <= 0):
        raise HTTPException(status_code=400, detail="coverage_kwh must be a finite number > 0")
    # Real certificates have a vintage: contractual instruments must be dated so a
    # single-year REC can't silently blanket an org's entire history.
    if instrument_type in contractual:
        if not (start_date and end_date):
            raise HTTPException(status_code=400,
                                detail="contractual instruments (rec/ppa/supplier_specific) require start_date and end_date")
        if _parse_iso_date(start_date) is None or _parse_iso_date(end_date) is None:
            raise HTTPException(status_code=400, detail="dates must be ISO format YYYY-MM-DD")
    # Idempotency, in the house style of /activities/upload_csv (hashes the file) and
    # /credits (refuses a duplicate registry serial). A market instrument submitted twice
    # is NOT a harmless retry: each copy declares its own coverage_kwh, the pool consumes
    # them cumulatively, and the published market-based Scope 2 falls by the duplicate's
    # worth — to zero where the claim is 100% renewable, while the disclosure gate
    # passed. There is no serial-number field on this model, so the system cannot tell
    # two identical certificates apart from one sent twice; it refuses, and says how to
    # declare a genuinely separate one.
    from .services.instruments import find_duplicate, submission_hash as _sub_hash
    market_norm = market.strip() if market else None
    fields = dict(instrument_type=instrument_type, kg_co2e_per_kwh=kg_co2e_per_kwh,
                  coverage_kwh=coverage_kwh, gwp_set=gwp_set, market=market_norm,
                  start_date=start_date, end_date=end_date)
    submission_hash = _sub_hash(org.id, **fields)
    # Matched on the FIELDS, not on the stored hash. A row written before the hash
    # column existed carries NULL and a hash lookup cannot see it, so the check would
    # have protected only instruments created after the migration while every one
    # already in the database stayed freely duplicable. The hash's unique index still
    # closes the race a query cannot.
    clash = find_duplicate(db, MarketInstrument, org.id, **fields)
    if clash is not None:
        # Names the instrument it duplicates: "no" alone leaves the caller unable to tell
        # a replay apart from a genuine second certificate.
        _refuse(409,
                "an identical market instrument is already registered for this "
                "organisation — a second copy would declare the same coverage twice and "
                "understate market-based Scope 2. If this is a genuinely separate "
                "certificate, submit it with its own coverage window, or raise the "
                "existing instrument's coverage_kwh to the combined volume.",
                conflicting_instrument_id=clash.id,
                remedy="distinct coverage window, or raise coverage_kwh on "
                       f"instrument {clash.id}")
    inst = MarketInstrument(organisation_id=org.id, instrument_type=instrument_type,
                            kg_co2e_per_kwh=kg_co2e_per_kwh, coverage_kwh=coverage_kwh,
                            gwp_set=gwp_set, market=market_norm,
                            start_date=start_date,
                            end_date=end_date, description=description,
                            submission_hash=submission_hash)
    db.add(inst)
    try:
        db.commit()
    except IntegrityError:
        # Two identical submissions racing each other both read "no existing row" above
        # and both reach here; the unique index is what actually decides it.
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="an identical market instrument is already registered for this "
                   "organisation — a second copy would declare the same coverage twice "
                   "and understate market-based Scope 2.")
    db.refresh(inst)
    return {"id": inst.id, "organisation_id": org.id, "instrument_type": inst.instrument_type,
            "kg_co2e_per_kwh": inst.kg_co2e_per_kwh, "coverage_kwh": inst.coverage_kwh,
            "gwp_set": inst.gwp_set}


@app.post("/calculate/run")
def run_calculation(gwp_set: str = Query("AR6"),
                    reporting_period_id: Optional[int] = None,
                    include_financed: Optional[bool] = None,
                    financed_as_of: Optional[str] = None,
                    financed_include_scope3: bool = True,
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    # Normalise + validate the GWP set: an unknown value (e.g. "ar6" typo) would
    # otherwise silently bucket every activity as gwp_mismatch (total = 0, status
    # complete) or crash a per-gas run with an opaque 500.
    gwp_set = (gwp_set or "").strip().upper()
    if gwp_set not in SUPPORTED_GWP_SETS:
        raise HTTPException(status_code=400,
                            detail=f"gwp_set must be one of {list(SUPPORTED_GWP_SETS)}")
    financed_as_of = canonical_day(financed_as_of, "financed_as_of")
    _own_records(db, org.id, (ReportingPeriod, reporting_period_id))   # 404 before any write
    # A line still resting on a PACT figure its supplier has withdrawn goes to review
    # before the run counts it, and the run looks again as it commits: one that priced a
    # figure withdrawn meanwhile is computed again (services/pact_withdrawal).
    from .services.pact_withdrawal import WithdrawnMeanwhile, compute_current
    try:
        run = compute_current(db, org.id, gwp_set=gwp_set,
                              reporting_period_id=reporting_period_id,
                              include_financed=include_financed, financed_as_of=financed_as_of,
                              financed_include_scope3=financed_include_scope3)
    except ReportingPeriodError as exc:
        db.rollback()                   # the release goes with the refused run
        raise HTTPException(status_code=400, detail=str(exc))
    except WithdrawnMeanwhile as exc:   # every attempt met one, or a void: nothing written
        db.rollback()
        _refuse(503, str(exc), **exc.context)
    except _finite.NonFiniteRun as exc:  # a figure is not finite: the run was rolled back
        db.rollback()
        fixes = _finite.remedies(db, exc.found, reporting_period_id, gwp_set,
                                 include_financed=include_financed, financed_as_of=financed_as_of,
                                 financed_include_scope3=financed_include_scope3)
        _refuse(422, exc.explained(fixes), not_finite=exc.found[:100],
                not_finite_count=len(exc.found), remedies=fixes)
    return JSONResponse(summary(db, organisation_id=org.id, run_id=run.id))


@app.get("/results/summary")
def get_summary(run_id: Optional[int] = None,
                org: Organisation = Depends(current_org),
                db: Session = Depends(get_db)):
    return JSONResponse(summary(db, organisation_id=org.id, run_id=run_id))


@app.get("/runs")
def list_runs(request: Request, limit: Optional[int] = None, offset: Optional[int] = None,
              org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """This organisation's runs, newest first.

    SHAPE CHANGE: was a bare JSON array capped at 50 with nothing saying so — an org
    with 60 runs saw 50 and had no way to learn the other 10 existed. Now an object
    carrying `runs` and the standard `page` block.
    """
    from .services.pagination import next_link_headers, page_block, page_of_query
    limit, offset = _page_args(limit, offset)
    q = db.query(CalculationRun).filter(CalculationRun.organisation_id == org.id)\
        .order_by(CalculationRun.id.desc())
    page = page_of_query(q, limit, offset)
    # reporting_period_id is ADDITIVE and load-bearing for the client: without it two
    # runs are distinguishable only by timestamp and total, so a preparer could not tell
    # a year's run from a whole-history one, nor pick a prior period as a comparative.
    body = {"runs": [{"id": r.id, "created_at": r.created_at, "gwp_set": r.gwp_set,
                      "status": r.status, "total_co2e": r.total_co2e,
                      "total_co2e_market": r.total_co2e_market,
                      "reporting_period_id": r.reporting_period_id,
                      "mapped": r.mapped, "total_activities": r.total_activities}
                     for r in page["rows"]],
            "page": page_block(page, limit, offset)}
    return JSONResponse(body, headers=next_link_headers(request, page))


@app.get("/runs/{run_id}/lineage")
def get_run_lineage(run_id: int, request: Request, limit: Optional[int] = None,
                    offset: Optional[int] = None,
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    """Full lineage for one immutable run: every line item with its FROZEN
    calculation detail (factor id/version, unit conversion, per-gas GWPs,
    market allocation, spend normalization, DQ) joined to its source activity.
    The assurer drill-down: any figure -> source record -> pinned factor.

    PAGINATED (default 100 line items). This response was unbounded: a large run
    returned 65.5 MB in one body and peaked 746 MB RSS serialising it. `page.has_more`
    and the `Link: rel="next"` header walk the rest; `run` and `exclusions` repeat on
    every page so a page is self-describing.
    """
    from .models import CalculationRun, EmissionLineItem
    from .services.dates import date_note
    from .services.frozen import line_detail, parse_detail, run_exclusions
    run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                          CalculationRun.organisation_id == org.id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run not found for this organisation")
    from .services.pagination import next_link_headers, page_block, page_of_query
    limit, offset = _page_args(limit, offset)
    q = db.query(EmissionLineItem, ActivityRecord)\
        .join(ActivityRecord, ActivityRecord.id == EmissionLineItem.activity_id)\
        .filter(EmissionLineItem.run_id == run.id)\
        .order_by(EmissionLineItem.id)
    page = page_of_query(q, limit, offset)
    rows = page["rows"]
    body = {
        "run": {"id": run.id, "created_at": run.created_at, "gwp_set": run.gwp_set,
                "status": run.status, "total_co2e": run.total_co2e,
                "total_co2e_market": run.total_co2e_market,
                "total_biogenic_co2e": run.total_biogenic_co2e,
                **served_pool(db, run).reason_entry("total_biogenic_co2e_reason"),
                "reporting_period_id": run.reporting_period_id},
        **run_exclusions(run),
        "page": page_block(page, limit, offset),
        "line_items": [{
            "id": li.id, "scope": li.scope, "method": li.method, "co2e": li.co2e,
            **line_detail(li.details),
            "activity": {"id": a.id, "date": a.date, "category": a.category,
                         "subcategory": a.subcategory, "description": a.description,
                         "quantity": a.quantity, "unit": a.unit, "geo": a.geo,
                         "source_file": a.source_file, "voided_at": a.voided_at,
                         **date_note(a.date, parse_detail(li.details))},
        } for li, a in rows],
    }
    return JSONResponse(body, headers=next_link_headers(request, page))


@app.get("/runs/{run_id}/uncertainty")
def get_run_uncertainty(run_id: int,
                        method: str = "location",
                        correlation: str = DEFAULT_CORRELATION,
                        iterations: int = DEFAULT_ITERATIONS,
                        confidence: float = 0.95,
                        top_n: int = 10,
                        include_crosswalk: bool = False,
                        org: Organisation = Depends(current_org),
                        db: Session = Depends(get_db)):
    """Monte Carlo propagation of the run's frozen per-line pedigree sigmas.

    The interval an ESRS E1 / ISO 14064-1 / CDP uncertainty disclosure asks for,
    derived from distributions the calculation already froze onto every line. Reads
    only the frozen run, so re-running it on a filed run returns bit-identical
    numbers years later; ``reproducibility.input_fingerprint`` proves which inputs
    produced them.

    ``correlation`` defaults to ``by_factor`` — lines sharing an emission factor
    share that factor's error. The response also carries the ``independent`` and
    ``perfect`` bounds so the reader sees how much the answer rests on that choice.

    By default the interval is pedigree only. ``include_crosswalk=true`` adds the
    measured variance of each line's declared classification chain (crosswalk), and is
    the interval to disclose when any line carries a quantified chain
    (``crosswalk.lines_with_quantified_chain`` in this response).
    """
    run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                          CalculationRun.organisation_id == org.id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run not found for this organisation")
    result = propagate(db, run.id, method=method, correlation=correlation,
                       iterations=iterations, confidence=confidence, top_n=top_n,
                       include_crosswalk=include_crosswalk, pool_of=served_pool)
    # A refusal caused by a bad PARAMETER is a client error; a refusal caused by the
    # run's own data (no lines, no quantified uncertainty) is a legitimate 200 answer
    # that says so — the caller asked a valid question and this is the true reply.
    if not result.get("available") and "run_id" not in result:
        raise HTTPException(status_code=400, detail=result.get("reason", "invalid request"))
    return JSONResponse(result)


@app.get("/reports/summary.txt")
def get_plain_report(run_id: Optional[int] = None,
                     org: Organisation = Depends(current_org),
                     db: Session = Depends(get_db)):
    from .services.printed_sum import sum_note
    s = summary(db, organisation_id=org.id, run_id=run_id)
    kg, lost = _finite.kg, _finite.sanitise(s).get("non_finite_figures")
    lines = [f"Total (location-based): {kg(s['total_co2e'])}"]
    if s.get("run"):
        lines.append(f"Total (market-based):   {kg(s.get('total_co2e_market', 0.0))}")
        lines.append(f"(run #{s['run']['id']}, {s['run']['gwp_set']}, {s['run']['created_at']})")
    if lost:
        lines.append("NOT STATED: " + lost["reason"])
    lines.append("\nBy scope:")
    for row in s["by_scope"]:
        lines.append(f"  Scope {row['scope']}: {kg(row['co2e'])}")
    if not lost:    # a figure not stated cannot be summed; NOT STATED says why
        lines.extend(sum_note(s["total_co2e"], [row["co2e"] for row in s["by_scope"]]))
    # This renderer PRINTS the scope split, so it must print the caveat when part of that
    # split was guessed from an unrecognised category — otherwise the plain-text report is
    # the one place the assumption becomes invisible.
    _sa = s.get("scope_assumptions")
    if _sa:
        lines.append("  ASSUMED SCOPE 3 (unrecognised category, activity count): "
                     + ", ".join(f"{c}={n}" for c, n in sorted(
                         _sa["assumed_scope3_by_category"].items())))
        lines.append("  " + _sa["note"])
    lines.append("\nBy category:")
    for row in s["by_category"]:
        lines.append(f"  {row.get('category','?')}: {kg(row.get('co2e', 0.0))}")
    if not lost:    # a figure not stated cannot be summed; NOT STATED says why
        lines.extend(sum_note(s["total_co2e"], [row.get("co2e", 0.0) for row in s["by_category"]]))
    cov = s.get("coverage")
    if cov:
        from .services.run_coverage import coverage_shown
        lines.append(f"\nCoverage: {coverage_shown(cov, '{pct}% ({basis})')}; "
                     f"{cov['activities_calculated']}/{cov['activities_total']} activities")
        if cov.get("warning"):
            lines.append("WARNING: " + cov["warning"])
    if s.get("partial"):
        lines.append(f"PARTIAL RUN — excluded: {s.get('partial_reasons')}")
    if s.get("notes"):
        lines.append("\nNotes: " + s["notes"])
    return PlainTextResponse("\n".join(lines))


def require_admin(x_admin_key: Optional[str] = Header(None)) -> None:
    """Reference data (FX/CPI) is GLOBAL — every tenant's spend calculations
    depend on it, so writes need the platform admin credential, not any org's
    API key. Disabled entirely when no admin key is configured.

    A MISSING admin key is 401, for the same reason a missing API key is: declared
    `Header(...)` it was request validation's refusal, so omitting the header produced a
    422 with an array body while sending a wrong one produced a 401 with a string.
    """
    import os
    admin_key = os.environ.get("ADMIN_API_KEY")
    if not admin_key:
        raise HTTPException(status_code=503,
                            detail="reference-data administration disabled "
                                   "(ADMIN_API_KEY not configured)")
    if not x_admin_key:
        raise HTTPException(status_code=401,
                            detail="missing admin key — send it in the X-Admin-Key header")
    if not _secret_matches(x_admin_key, admin_key):
        raise HTTPException(status_code=401, detail="invalid admin key")


@app.post("/reference/fx_rates")
def add_fx_rate(base_currency: str = Query(...), quote_currency: str = Query(...),
                year: int = Query(...), rate: float = Query(...),
                _: None = Depends(require_admin), db: Session = Depends(get_db)):
    """Append-only: corrections insert a NEW row (latest wins); history preserved."""
    from .services.calc import _utcnow_iso
    if not math.isfinite(rate) or rate <= 0:
        raise HTTPException(status_code=400, detail="rate must be a finite number > 0")
    row = FxRate(base_currency=base_currency.upper(), quote_currency=quote_currency.upper(),
                 year=year, rate=rate, recorded_at=_utcnow_iso())
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "base_currency": row.base_currency,
            "quote_currency": row.quote_currency, "year": row.year, "rate": row.rate}


@app.post("/reference/residual_mix_rates")
def add_residual_mix_rate(market: str = Query(...), year: int = Query(...),
                          status: str = Query("published"),
                          kg_co2e_per_kwh: Optional[float] = Query(None),
                          gas_basis: str = Query("co2e"),
                          publisher: str = Query(...),
                          gwp_set: Optional[str] = Query(None),
                          publication: Optional[str] = Query(None),
                          source_url: Optional[str] = Query(None),
                          published_at: Optional[str] = Query(None),
                          _: None = Depends(require_admin), db: Session = Depends(get_db)):
    """A PUBLISHED residual-mix rate for one market and year (append-only).

    Admin-guarded like every other reference table: this is GLOBAL data and every
    tenant's market-based Scope 2 figure depends on it, so it needs the platform
    credential rather than an org key. Corrections INSERT a new row — never edit in
    place, which the run gate detects and blocks (RM-B5).

    `status='not_published'` records an ATTESTED absence for a market where no residual
    mix exists — a fact an assurer needs on file, not an empty query result.
    """
    from .services.calc import _utcnow_iso, _parse_iso_date
    from .services.residual_mix import market_key
    from .models import ResidualMixRate
    mkey = market_key(market)
    if not mkey:
        raise HTTPException(status_code=400, detail="market must be a non-blank key")
    _refuse_too_long("market", mkey, read_as=" in upper case, as it is stored")
    if status not in ("published", "not_published"):
        raise HTTPException(status_code=400,
                            detail="status must be published | not_published")
    if not (1990 <= year <= 2100):
        raise HTTPException(status_code=400, detail="year must be between 1990 and 2100")
    if gas_basis not in ("co2", "co2e"):
        raise HTTPException(status_code=400, detail="gas_basis must be co2 | co2e")
    if not (publisher or "").strip():
        raise HTTPException(status_code=400,
                            detail="publisher is required — a rate without a named "
                                   "publisher is an assertion, not reference data; "
                                   "record it as a MarketInstrument instead")
    if status == "published":
        if kg_co2e_per_kwh is None or not math.isfinite(kg_co2e_per_kwh) \
                or kg_co2e_per_kwh <= 0:
            raise HTTPException(status_code=400,
                                detail="a published residual mix needs a finite "
                                       "kg_co2e_per_kwh > 0")
    else:
        if kg_co2e_per_kwh is not None:
            raise HTTPException(status_code=400,
                                detail="status=not_published cannot carry a rate")
        if len((publication or "").strip()) < 20:
            raise HTTPException(status_code=400,
                                detail="an asserted absence must carry its attestation "
                                       "(min 20 chars in `publication`)")
    if published_at and _parse_iso_date(published_at) is None:
        raise HTTPException(status_code=400, detail="published_at must be an ISO date")
    row = ResidualMixRate(
        market=mkey, year=year, status=status, kg_co2e_per_kwh=kg_co2e_per_kwh,
        gas_basis=gas_basis, publisher=publisher.strip(),
        gwp_set=(gwp_set.strip().upper() if gwp_set else None),
        publication=publication, source_url=source_url, published_at=published_at,
        recorded_at=_utcnow_iso())
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "market": row.market, "year": row.year, "status": row.status,
            "kg_co2e_per_kwh": row.kg_co2e_per_kwh, "publisher": row.publisher}


@app.get("/reference/residual_mix_rates")
def list_residual_mix_rates(market: Optional[str] = Query(None),
                            year: Optional[int] = Query(None),
                            org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db)):
    """Read the residual-mix series. Ships WITH the writer on purpose: without it the
    gate's "no residual mix on file for DE 2025" is a dead end a preparer cannot verify
    or act on."""
    from .services.residual_mix import market_key
    from .models import ResidualMixRate
    q = db.query(ResidualMixRate)
    if market:
        q = q.filter(ResidualMixRate.market == market_key(market))
    if year:
        q = q.filter(ResidualMixRate.year == year)
    rows = q.order_by(ResidualMixRate.market, ResidualMixRate.year,
                      ResidualMixRate.id.desc()).all()
    return {"count": len(rows), "rates": [{
        "id": r.id, "market": r.market, "year": r.year, "status": r.status,
        "kg_co2e_per_kwh": r.kg_co2e_per_kwh, "gas_basis": r.gas_basis,
        "gwp_set": r.gwp_set, "publisher": r.publisher, "publication": r.publication,
        "source_url": r.source_url, "published_at": r.published_at,
        "recorded_at": r.recorded_at,
    } for r in rows], "note": "Append-only: the newest row for a (market, year) wins; "
                              "corrections are INSERTs, never edits."}


@app.post("/reference/price_indices")
def add_price_index(currency: str = Query(...), year: int = Query(...),
                    index_value: float = Query(...),
                    _: None = Depends(require_admin), db: Session = Depends(get_db)):
    """Append-only: corrections insert a NEW row (latest wins); history preserved."""
    from .services.calc import _utcnow_iso
    if not math.isfinite(index_value) or index_value <= 0:
        raise HTTPException(status_code=400, detail="index_value must be a finite number > 0")
    row = PriceIndex(currency=currency.upper(), year=year, index_value=index_value,
                     recorded_at=_utcnow_iso())
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "currency": row.currency, "year": row.year,
            "index_value": row.index_value}


@app.post("/cbam/goods")
def add_cbam_good(request: Request, cn_code: str = Query(...),
                  quantity_tonnes: float = Query(...),
                  origin_country: str = Query(...), import_date: str = Query(...),
                  actual_direct_t_per_t: Optional[float] = None,
                  actual_indirect_t_per_t: Optional[float] = None,
                  actual_verified: bool = False,
                  carbon_price_paid_eur_per_t: Optional[float] = None,
                  body: Optional[CbamGoodBody] = None,
                  org: Organisation = Depends(current_org),
                  db: Session = Depends(get_db)):
    from .models import CbamGood
    _reject_narrative_query_params(request, "description", "installation")
    description = body.description if body else None
    installation = body.installation if body else None
    if not math.isfinite(quantity_tonnes) or quantity_tonnes <= 0:
        raise HTTPException(status_code=400, detail="quantity_tonnes must be a finite number > 0")
    for name, v in (("actual_direct_t_per_t", actual_direct_t_per_t),
                    ("actual_indirect_t_per_t", actual_indirect_t_per_t),
                    ("carbon_price_paid_eur_per_t", carbon_price_paid_eur_per_t)):
        if v is not None and (not math.isfinite(v) or v < 0):
            raise HTTPException(status_code=400, detail=f"{name} must be a finite number >= 0")
    if _parse_iso_date(import_date) is None:
        raise HTTPException(status_code=400, detail="import_date must be ISO format YYYY-MM-DD")
    good = CbamGood(organisation_id=org.id, cn_code=cn_code.strip(),
                    description=description, quantity_tonnes=quantity_tonnes,
                    origin_country=origin_country.upper(), import_date=import_date,
                    installation=installation,
                    actual_direct_t_per_t=actual_direct_t_per_t,
                    actual_indirect_t_per_t=actual_indirect_t_per_t,
                    actual_verified=actual_verified,
                    carbon_price_paid_eur_per_t=carbon_price_paid_eur_per_t)
    db.add(good); db.commit(); db.refresh(good)
    return {"id": good.id, "cn_code": good.cn_code, "quantity_tonnes": good.quantity_tonnes}


@app.get("/reports/cbam")
def get_cbam_declaration(year: DbInt,
                         ets_price_eur_per_t: Optional[float] = None,
                         org: Organisation = Depends(current_org),
                         db: Session = Depends(get_db)):
    """CBAM annual declaration payload with fail-closed gates."""
    return JSONResponse(with_guidance(_report("cbam", db, org, year=year,
                                              ets_price_eur_per_t=ets_price_eur_per_t)))


# A typo'd good_category puts a line outside INDIRECT_IN_OBLIGATION, silently dropping
# indirect emissions from the obligation for cement/fertilisers/electricity — an
# understatement, so the category is closed-vocabulary at the boundary.
CBAM_GOOD_CATEGORIES = {"iron_steel", "aluminium", "cement", "fertilisers",
                        "hydrogen", "electricity"}


def _check_cbam_category(good_category: str) -> None:
    if good_category not in CBAM_GOOD_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"good_category must be one of "
                   f"{', '.join(sorted(CBAM_GOOD_CATEGORIES))}")


def _check_origin_country(origin_country: Optional[str]) -> None:
    code = (origin_country or "").strip()
    if code and (len(code) != 2 or not code.isalpha()):
        raise HTTPException(status_code=400,
                            detail="origin_country must be an ISO 3166-1 alpha-2 code "
                                   "(e.g. CN), or omitted for a country-agnostic row")


@app.post("/reference/cbam_defaults")
def add_cbam_default(cn_code_prefix: str = Query(...), good_category: str = Query(...),
                     direct_t_co2e_per_t: float = Query(...),
                     indirect_t_co2e_per_t: float = Query(...),
                     valid_year: int = Query(...),
                     origin_country: Optional[str] = Query(
                         None, description="ISO country code; omit for a country-agnostic "
                                           "fallback row"),
                     _: None = Depends(require_admin), db: Session = Depends(get_db)):
    """Append-only, admin-gated (global reference data, same doctrine as FX/CPI)."""
    from .models import CbamDefaultValue
    from .services.calc import _utcnow_iso
    for name, v in (("direct_t_co2e_per_t", direct_t_co2e_per_t),
                    ("indirect_t_co2e_per_t", indirect_t_co2e_per_t)):
        if not math.isfinite(v) or v < 0:
            raise HTTPException(status_code=400, detail=f"{name} must be a finite number >= 0")
    # An empty/short prefix would match (hijack) every CN code.
    if not cn_code_prefix.strip().isdigit() or len(cn_code_prefix.strip()) < 2:
        raise HTTPException(status_code=400,
                            detail="cn_code_prefix must be numeric, at least 2 digits")
    _check_cbam_category(good_category)
    _check_origin_country(origin_country)
    row = CbamDefaultValue(cn_code_prefix=cn_code_prefix.strip(),
                           origin_country=(origin_country or "").strip().upper() or None,
                           good_category=good_category, valid_year=valid_year,
                           direct_t_co2e_per_t=direct_t_co2e_per_t,
                           indirect_t_co2e_per_t=indirect_t_co2e_per_t,
                           recorded_at=_utcnow_iso())
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "cn_code_prefix": row.cn_code_prefix,
            "origin_country": row.origin_country}


@app.post("/reference/cbam_benchmarks")
def add_cbam_benchmark(cn_code_prefix: str = Query(...), good_category: str = Query(...),
                       benchmark_t_co2e_per_t: float = Query(...),
                       valid_year: int = Query(...),
                       basis: Optional[str] = Query(
                           None, description="e.g. process-related, or including precursors"),
                       _: None = Depends(require_admin), db: Session = Depends(get_db)):
    """EU production benchmarks — the basis of the CBAM free-allocation adjustment.

    Append-only, admin-gated. A wrong benchmark moves the certificate count directly, so
    this is reference data with the same doctrine as FX/CPI and the default values.
    """
    from .models import CbamBenchmark
    from .services.calc import _utcnow_iso
    if not math.isfinite(benchmark_t_co2e_per_t) or benchmark_t_co2e_per_t < 0:
        raise HTTPException(status_code=400,
                            detail="benchmark_t_co2e_per_t must be a finite number >= 0")
    if not cn_code_prefix.strip().isdigit() or len(cn_code_prefix.strip()) < 2:
        raise HTTPException(status_code=400,
                            detail="cn_code_prefix must be numeric, at least 2 digits")
    _check_cbam_category(good_category)
    row = CbamBenchmark(cn_code_prefix=cn_code_prefix.strip(), good_category=good_category,
                        benchmark_t_co2e_per_t=benchmark_t_co2e_per_t, basis=basis,
                        valid_year=valid_year, recorded_at=_utcnow_iso())
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "cn_code_prefix": row.cn_code_prefix,
            "benchmark_t_co2e_per_t": row.benchmark_t_co2e_per_t}


@app.post("/lca/assessments")
def create_lca_assessment(name: str = Query(...), standard: str = Query(...),
                          functional_unit: str = Query(...),
                          functional_unit_quantity: float = 1.0, gwp_set: str = "AR6",
                          org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import LcaAssessment
    from .services.lca import STANDARDS
    from .services.calc import _utcnow_iso
    if standard not in STANDARDS:
        raise HTTPException(status_code=400, detail=f"standard must be one of {sorted(STANDARDS)}")
    if not math.isfinite(functional_unit_quantity) or functional_unit_quantity <= 0:
        raise HTTPException(status_code=400, detail="functional_unit_quantity must be finite > 0")
    a = LcaAssessment(organisation_id=org.id, name=name, standard=standard,
                      functional_unit=functional_unit,
                      functional_unit_quantity=functional_unit_quantity,
                      gwp_set=gwp_set, created_at=_utcnow_iso())
    db.add(a); db.commit(); db.refresh(a)
    return {"id": a.id, "name": a.name, "standard": a.standard}


def _own_assessment(db: Session, org: Organisation, assessment_id: int):
    from .models import LcaAssessment
    a = db.query(LcaAssessment).filter(LcaAssessment.id == assessment_id,
                                       LcaAssessment.organisation_id == org.id).first()
    if a is None:
        raise HTTPException(status_code=404, detail="assessment not found for this organisation")
    return a


@app.post("/lca/assessments/{assessment_id}/items")
def add_lca_item(assessment_id: int, request: Request, stage: str = Query(...),
                 quantity: float = Query(...), unit: str = Query(...),
                 factor_id: int = Query(...), allocation_factor: float = 1.0,
                 body: Optional[LcaItemBody] = None,
                 org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import LcaItem
    _reject_narrative_query_params(request, "description")
    description = body.description if body else None
    from .services.lca import valid_stage
    a = _own_assessment(db, org, assessment_id)
    if not valid_stage(a.standard, stage):
        raise HTTPException(status_code=400,
                            detail=f"invalid stage {stage!r} for {a.standard} "
                                   f"(EN standards require a module code like A1-A3, C3, B6)")
    if not (0.0 <= allocation_factor <= 1.0):
        raise HTTPException(status_code=400, detail="allocation_factor must be in [0, 1]")
    _finite.number("quantity", quantity)      # finite only: Module D recovery is negative
    factor = _visible_factor(db, org, factor_id)
    _refuse_a_withdrawn_footprint(db, factor)
    it = LcaItem(assessment_id=a.id, stage=stage, description=description, quantity=quantity,
                 unit=unit, factor_id=factor_id, allocation_factor=allocation_factor)
    db.add(it); db.commit(); db.refresh(it)
    return {"id": it.id, "stage": it.stage, "factor_id": factor_id}


@app.get("/reports/lca/{assessment_id}")
def get_lca_report(assessment_id: DbInt, org: Organisation = Depends(current_org),
                   db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("lca", db, org, assessment_id=assessment_id)))


@app.get("/reports/rics/{assessment_id}")
def get_rics_report(assessment_id: DbInt, gia_unit: Optional[str] = Query(None),
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    """RICS Whole Life Carbon groupings (upfront / embodied / operational / whole-life,
    Module D separate) over an en_15978 building assessment, absolute and per unit area.

    Honest scope: GWP-fossil only (biogenic separate, not RICS sequestration accounting),
    and the carbon arithmetic in RICS groupings — not a full RICS-compliant WLCA. See the
    payload's not_covered.
    """
    return JSONResponse(with_guidance(
        _report("rics", db, org, assessment_id=assessment_id, gia_unit=gia_unit)))


@app.get("/reports/pef/{assessment_id}")
def get_pef_report(assessment_id: DbInt,
                   org: Organisation = Depends(current_org),
                   db: Session = Depends(get_db)):
    """A PEF-shaped single-category coverage map over one LCA assessment.

    Honest scope: the platform computes 1 of PEF's 16 EF 3.1 impact categories (Climate
    change), and only its GWP-fossil sub-indicator — NOT a PEF profile (no normalisation,
    weighting, single score, PEFCR compliance or verification). See the payload's
    pef_profile_status / not_produced.
    """
    return JSONResponse(with_guidance(_report("pef", db, org, assessment_id=assessment_id)))


@app.get("/reports/epd/{assessment_id}")
def get_epd_report(assessment_id: DbInt, pcr_reference: Optional[str] = Query(None),
                   programme_operator: Optional[str] = Query(None),
                   org: Organisation = Depends(current_org),
                   db: Session = Depends(get_db)):
    """An ISO 14025 / EN 15804 EPD-shaped GWP declaration over one LCA assessment.

    Honest scope: the quantitative GWP core a verifier would check, not a verified EPD,
    and the GWP indicator only (the further EN 15804+A2 impact categories are not
    produced). See the payload's verification_status / not_covered.
    """
    return JSONResponse(with_guidance(
        _report("epd", db, org, assessment_id=assessment_id, pcr_reference=pcr_reference,
                programme_operator=programme_operator)))


def _finite_financed(outstanding, denominator, s1, s2, s3) -> None:
    """400 unless the run can hold what the position finances: `pcaf.position_financed`,
    the rule every run and report computes it by, in the kg a run holds it in."""
    from .models import FinancedPosition
    from .services.pcaf import position_financed
    t = position_financed(FinancedPosition(
        outstanding_amount=outstanding, attribution_denominator=denominator,
        investee_scope1_tco2e=s1, investee_scope2_tco2e=s2, investee_scope3_tco2e=s3,
        data_quality_score=5), include_scope3=True)["financed_total_tco2e"]
    if not math.isfinite(t * 1000.0):
        raise HTTPException(status_code=400, detail=(
            f"the financed emissions this position attributes are not a finite number of "
            f"kgCO2e: outstanding_amount / attribution_denominator x the investee's "
            f"emissions is {t:.6g} tCO2e, and a run holds it in kg (x1000). No run could "
            f"include it, and no route corrects or removes a stored position."))


@app.post("/finance/positions")
def add_financed_position(investee_name: str = Query(...), asset_class: str = Query(...),
                          currency: str = Query(...), outstanding_amount: float = Query(...),
                          attribution_denominator: float = Query(...),
                          investee_scope1_tco2e: float = 0.0, investee_scope2_tco2e: float = 0.0,
                          investee_scope3_tco2e: Optional[float] = None,
                          investee_revenue_millions: Optional[float] = None,
                          data_quality_score: int = 5, as_of_date: Optional[str] = None,
                          org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import FinancedPosition
    from .services.pcaf import ASSET_CLASSES
    from .services.calc import _utcnow_iso
    if asset_class not in ASSET_CLASSES:
        raise HTTPException(status_code=400, detail=f"asset_class must be one of {sorted(ASSET_CLASSES)}")
    if not (1 <= data_quality_score <= 5):
        raise HTTPException(status_code=400, detail="data_quality_score must be 1..5 (PCAF)")
    for name, v in (("outstanding_amount", outstanding_amount),
                    ("attribution_denominator", attribution_denominator),
                    ("investee_scope1_tco2e", investee_scope1_tco2e),
                    ("investee_scope2_tco2e", investee_scope2_tco2e),
                    ("investee_scope3_tco2e", investee_scope3_tco2e),
                    ("investee_revenue_millions", investee_revenue_millions)):
        _finite.number(name, v, low=0)
    if attribution_denominator <= 0:
        raise HTTPException(status_code=400, detail="attribution_denominator must be > 0")
    _finite_financed(outstanding_amount, attribution_denominator, investee_scope1_tco2e,
                     investee_scope2_tco2e, investee_scope3_tco2e)
    as_of_date = canonical_day(as_of_date, "as_of_date")   # the date a cutoff compares
    p = FinancedPosition(organisation_id=org.id, investee_name=investee_name,
                         asset_class=asset_class, currency=currency.upper(),
                         outstanding_amount=outstanding_amount,
                         attribution_denominator=attribution_denominator,
                         investee_scope1_tco2e=investee_scope1_tco2e,
                         investee_scope2_tco2e=investee_scope2_tco2e,
                         investee_scope3_tco2e=investee_scope3_tco2e,
                         investee_revenue_millions=investee_revenue_millions,
                         data_quality_score=data_quality_score, as_of_date=as_of_date,
                         created_at=_utcnow_iso())
    db.add(p); db.commit(); db.refresh(p)
    return {"id": p.id, "investee_name": p.investee_name, "asset_class": p.asset_class}


@app.get("/reports/pcaf")
def get_pcaf_report(include_scope3: bool = True, as_of: Optional[str] = None,
                    org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("pcaf", db, org, include_scope3=include_scope3,
                                              as_of=as_of)))


# --- GHG Protocol Land Sector & Removals: inventory removals ------------------

@app.post("/removals")
def create_removal(removal_category: str = Query(...), method: str = Query(...),
                   scope: str = Query(...), quantity_tco2e: float = Query(...),
                   quantification_method: str = Query(...),
                   reporting_period_id: Optional[int] = None,
                   record_kind: str = "removal", reverses_record_id: Optional[int] = None,
                   entity_id: Optional[int] = None, storage_medium: Optional[str] = None,
                   expected_durability_years: Optional[int] = None,
                   monitoring_method: Optional[str] = None,
                   monitoring_period_years: Optional[int] = None,
                   reversal_accounting: Optional[str] = None,
                   attribute_retained: bool = True,
                   credit_registry: Optional[str] = None, credit_serial_if_sold: Optional[str] = None,
                   uncertainty_pct: Optional[float] = None, buffer_pct: Optional[float] = None,
                   vintage_year: Optional[int] = None, as_of_date: Optional[str] = None,
                   stands_for_record_id: Optional[int] = None,
                   org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Record an inventory carbon removal (GHG Protocol Land Sector & Removals).

    The org's OWN within-boundary sequestration — NOT a purchased offset credit. It is
    reported separately from gross emissions and never netted into the total. Permanence
    metadata is disclosed as recorded; a land-based removal without monitoring and
    reversal accounting blocks the disclosure (it is not reportable). A removal recorded
    with a `credit_serial_if_sold` was sold, whatever `attribute_retained` says, and
    blocks the statement as a double claim (services/removals.py R4).

    `uncertainty_pct` and `buffer_pct` are 0 to 100; `expected_durability_years` and
    `monitoring_period_years` 0 or more; `vintage_year` 1990 to this year; `as_of_date`
    one day, YYYY-MM-DD. The same removal sent again is 409, naming the record already
    there; one entered by mistake is voided (POST /removals/{id}/void).

    `stands_for_record_id`, in a period that restates a filed year, is the filed year's
    record that this one puts right: that one is then not carried (POST /removals/carry).
    """
    from .models import RemovalRecord, ReportingEntity
    from .services import carbon_register, register_numbers
    from .services.calc import _utcnow_iso
    if removal_category not in ("technological", "land_based"):
        raise HTTPException(status_code=400, detail="removal_category must be technological|land_based")
    if record_kind not in ("removal", "reversal"):
        raise HTTPException(status_code=400, detail="record_kind must be removal|reversal")
    if scope not in ("1", "3"):
        raise HTTPException(status_code=400, detail="scope must be '1' (own ops) or '3' (value chain)")
    if quantification_method not in ("stock_difference", "gain_loss", "metered"):
        raise HTTPException(status_code=400,
                            detail="quantification_method must be stock_difference|gain_loss|metered")
    register_numbers.quantity("quantity_tco2e", quantity_tco2e)
    now = _utcnow_iso()
    as_of_date = register_numbers.iso_day("as_of_date", as_of_date)
    register_numbers.removal_numbers(
        uncertainty_pct=uncertainty_pct, buffer_pct=buffer_pct,
        expected_durability_years=expected_durability_years,
        monitoring_period_years=monitoring_period_years, vintage_year=vintage_year,
        this_year=int(now[:4]))
    _own_records(db, org.id, (ReportingPeriod, reporting_period_id), (ReportingEntity, entity_id),
                 (RemovalRecord, reverses_record_id),
                 (RemovalRecord, stands_for_record_id))   # each one this org's own, or 404
    r = carbon_register.add_removal(db, org.id, dict(
        entity_id=entity_id, reporting_period_id=reporting_period_id, record_kind=record_kind,
        reverses_record_id=reverses_record_id, removal_category=removal_category,
        method=method, scope=scope, quantity_tco2e=quantity_tco2e,
        quantification_method=quantification_method, storage_medium=storage_medium,
        expected_durability_years=expected_durability_years,
        monitoring_method=monitoring_method, monitoring_period_years=monitoring_period_years,
        reversal_accounting=reversal_accounting, attribute_retained=attribute_retained,
        credit_registry=credit_registry, credit_serial_if_sold=credit_serial_if_sold,
        uncertainty_pct=uncertainty_pct, buffer_pct=buffer_pct, vintage_year=vintage_year,
        as_of_date=as_of_date), now, stands_for=stands_for_record_id)
    return {"id": r.id, "removal_category": r.removal_category, "record_kind": r.record_kind,
            "quantity_tco2e": r.quantity_tco2e,
            "note": f"To freeze it into the inventory, {_RUN_AGAIN}."
                    + carbon_register.taken_for(db, r)}


@app.post("/removals/carry")
def carry_removals(from_reporting_period_id: int = Query(...),
                   reporting_period_id: int = Query(...),
                   stands_for: list[str] = Query([]), instead: bool = False,
                   principal: "Principal" = Depends(current_principal),
                   db: Session = Depends(get_db)):
    """Copy a filed year's removals into the open period that restates it: a frozen period
    takes no new run, and a removal belongs to one period.

    The live removals of `from_reporting_period_id`, frozen, are copied into
    `reporting_period_id`, open and over exactly the same dates (409 otherwise), all or none.
    Each copy states what the record states; the copy of a reversal reverses the copy of its
    removal. A removal the period holds already, typed in again or voided there, is left as it
    is and listed, so the call sent again changes nothing. Compute the period afterwards.

    `stands_for`, once for each, is `<filed id>:<id>`: the second, a record of
    `reporting_period_id` or of a year filed in between, is the first put right, so the first
    is left out and its reversal re-emits the second. It is kept, and not asked again; a second
    answer about a record adds to the first. `instead=true` takes back what was said of these
    records before, with what followed from it, and names it; `<id>:<id>`, one record twice,
    does that and says nothing new. A record taken for another by its
    fields alone, and told not to be that one, is listed (GET /removals) as standing for itself:
    a removal of its own, until it is said which it is."""
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    from .services.restated_removals import carry_removals as carry
    _own_records(db, principal.org.id, (ReportingPeriod, from_reporting_period_id),
                 (ReportingPeriod, reporting_period_id))
    actor, actor_user_id = actor_fields(principal)
    return carry(db, principal.org.id, from_reporting_period_id, reporting_period_id,
                 stands_for=stands_for, instead=instead, actor=actor,
                 actor_user_id=actor_user_id, now=_utcnow_iso())


@app.get("/reports/removals")
def get_removals_report(run_id: Optional[DbInt] = None,
                        org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """The inventory-removals statement for a run (gross / removals / net + gate)."""
    return JSONResponse(with_guidance(_report("removals", db, org, run_id=run_id)))


# --- GHG Protocol Ch.3: the organisational boundary ---------------------------

@app.post("/organisations/consolidation")
def set_consolidation_approach(request: Request,
                               body: Optional[ConsolidationBody] = None,
                               approach: str = Query(...),
                               principal: "Principal" = Depends(current_principal),
                               db: Session = Depends(get_db)):
    """Set the org's GHGP Ch.3 consolidation approach and the reason for the choice.

    The approach decides what share of each entity's emissions is consolidated, so it
    is a determinant of every reported figure: compute each run again after changing it
    (POST /calculate/run). It is a judgement, so it records who stated it and when.
    """
    from .services.attribution import actor_fields
    from .services.boundary import APPROACHES
    from .services.calc import _utcnow_iso
    from .services.ghgp import is_boilerplate, MIN_JUSTIFICATION_CHARS
    org = principal.org
    _reject_narrative_query_params(request, "reason")
    reason = _require_body(body, "reason").reason
    if approach not in APPROACHES:
        raise HTTPException(status_code=400, detail=f"approach must be one of {list(APPROACHES)}")
    if is_boilerplate(reason):
        raise HTTPException(
            status_code=400,
            detail=f"a reason for the choice is required (>= {MIN_JUSTIFICATION_CHARS} chars, "
                   f"not boilerplate) — GHG Protocol Ch.3 asks a company to state and justify "
                   f"its chosen consolidation approach")
    org.consolidation_approach = approach
    org.consolidation_approach_reason = reason
    (org.consolidation_approach_actor,
     org.consolidation_approach_actor_user_id) = actor_fields(principal)
    org.consolidation_approach_decided_at = _utcnow_iso()
    db.commit()
    return {"consolidation_approach": approach,
            "decided_by": org.consolidation_approach_actor,
            "note": f"To apply it, {_RUN_AGAIN}: the approach changes the reported figures, and a "
                    "change of boundary triggers a GHG Protocol Ch.5 base-year recalculation "
                    "assessment."}


@app.post("/entities")
def create_entity(request: Request, name: str = Query(...),
                  accounting_category: str = Query(...),
                  equity_share_pct: Optional[float] = None,
                  financial_control: Optional[bool] = None,
                  joint_financial_control: Optional[bool] = None,
                  operational_control: Optional[bool] = None,
                  in_consolidated_accounting_group: Optional[bool] = None,
                  entity_ref: Optional[str] = None,
                  effective_from: Optional[str] = None, effective_to: Optional[str] = None,
                  body: Optional[EntityBody] = None,
                  principal: "Principal" = Depends(current_principal),
                  db: Session = Depends(get_db)):
    """Declare an operation inside the organisational boundary (GHGP Ch.3).

    The control facts are ASSERTED judgements, independent of ownership %: the same 20%
    associate is consolidated at 100% or 0% purely on whether operational control is
    asserted. NULL means "not asserted" (which blocks disclosure), never "no". Being
    judgements, they record the principal that asserted them (`declared_actor`). To change
    one, correct the entity (POST /entities/{id}/correct): its name is taken (409) until it
    is withdrawn (POST /entities/{id}/withdraw).
    """
    from .services import entity_corrections as entities
    from .services.attribution import actor_fields
    _reject_narrative_query_params(request, "equity_share_basis", "control_rationale")
    actor, actor_user_id = actor_fields(principal)
    e = entities.declare(db, principal.org.id, {
        "name": name, "entity_ref": entity_ref, "accounting_category": accounting_category,
        "equity_share_pct": equity_share_pct,
        "equity_share_basis": body.equity_share_basis if body else None,
        "financial_control": financial_control,
        "joint_financial_control": joint_financial_control,
        "operational_control": operational_control,
        "control_rationale": body.control_rationale if body else None,
        "in_consolidated_accounting_group": in_consolidated_accounting_group,
        "effective_from": effective_from, "effective_to": effective_to,
    }, actor=actor, actor_user_id=actor_user_id)
    return {"id": e.id, "name": e.name, "accounting_category": e.accounting_category,
            "note": f"Attribute activities to it (POST /activities/entity), then {_RUN_AGAIN}."}


@app.post("/entities/{entity_id}/correct")
def correct_entity(entity_id: DbInt, request: Request,
                   body: Optional[EntityCorrectionBody] = None,
                   principal: "Principal" = Depends(current_principal),
                   db: Session = Depends(get_db)):
    """Correct what a reporting entity states: its ownership share, a control judgement, its
    category, days, name, reference, or the reasons given for them.

    JSON body: any of those fields, and a REQUIRED non-blank `reason`. A field present is
    set; present as null it is cleared, which means "not asserted" and blocks disclosure
    where the boundary needs it (`name` and `accounting_category` cannot be cleared); absent
    it is untouched. The result is checked as a new entity is.

    A run already computed keeps the facts, shares and figures it froze. When what changed
    decides the boundary (`boundary_changed`), its reports refuse disclosure until it is
    computed again. Each correction is kept with who made it, why, and every changed value
    before and after (GET /entities/{id}/history). 404 for an entity that is not this
    organisation's, 409 for a name another of its entities has, 400 if nothing would change.
    """
    from .services import entity_corrections as entities
    from .services.attribution import actor_fields
    _reject_narrative_query_params(request, "reason", "equity_share_basis", "control_rationale")
    _meter_body_only(request, entities.CORRECTABLE)
    actor, actor_user_id = actor_fields(principal)
    fields = ({k: getattr(body, k) for k in body.model_fields_set if k != "reason"}
              if body is not None else {})
    return entities.correct(db, principal.org.id, entity_id, fields=fields,
                            reason=body.reason if body is not None else None,
                            actor=actor, actor_user_id=actor_user_id)


@app.post("/entities/{entity_id}/withdraw")
def withdraw_entity(entity_id: DbInt, request: Request,
                    body: Optional[EntityWithdrawalBody] = None,
                    principal: "Principal" = Depends(current_principal),
                    db: Session = Depends(get_db)):
    """Withdraw a reporting entity declared by mistake. JSON body: a REQUIRED non-blank
    `reason`, kept with who withdrew it and when. To change what an entity states, correct
    it instead (POST /entities/{entity_id}/correct).

    The row stays listed, withdrawn, and the withdrawal is final. The entity is in no run
    from then on, takes no correction and no attribution, and its name may be declared
    again. A run already computed keeps the entity as it froze it.

    404 for an entity that is not this organisation's; 409 for one withdrawn already, and
    while a live activity, a live removal record or a registered hourly meter is attributed
    to it: the answer names each (at most 50 ids of a kind, and how many there are) and the
    call that moves it.
    """
    from .services import entity_withdrawal
    from .services.attribution import actor_fields
    _reject_narrative_query_params(request, "reason")
    actor, actor_user_id = actor_fields(principal)
    return entity_withdrawal.withdraw(
        db, principal.org.id, entity_id, reason=body.reason if body is not None else None,
        actor=actor, actor_user_id=actor_user_id)


@app.get("/entities/{entity_id}/history")
def entity_history(entity_id: DbInt, org: Organisation = Depends(current_org),
                   db: Session = Depends(get_db)):
    """One reporting entity as it stands (`entity`), as it was first declared
    (`as_declared`), and every correction between, oldest first: who made it, when, why, and
    each changed value before and after. `withdrawal` is null while it is in the boundary."""
    from .services import entity_corrections as entities
    return entities.history(db, org.id, entity_id)


# --- Explicit activity ids: ALL OR NOTHING -------------------------------------------
# Every /activities/* declaration that takes `activity_ids` checks them here, before it
# writes anything. Filtering the ids by organisation and updating what remained turned an
# id that was not the caller's — mistyped, or another tenant's — into a 200 over fewer
# rows than were named, and the preparer believed every listed row was declared.

_MAX_ACTIVITY_ID = 2 ** 63 - 1        # the widest integer key the column can hold


def _named_activity_ids(db: Session, org_id: int,
                        activity_ids: Optional[str]) -> Optional[list]:
    """The ids an explicit `activity_ids` selector names, sorted and de-duplicated, or
    None when no selector was given. Refuses the whole request, before any write:

    - 400 for anything but comma-separated decimal integers (so a typo like "1_0" is not
      read as 10, and an id past the column's range is not a server error), or for a list
      that names nothing — never read as "no selector", which would widen the request;
    - 404 for ids that are not this organisation's activities. Another tenant's id and an
      id that exists nowhere get the same answer, so nothing discloses which exists;
    - 409 for a voided one (services/activity_void.py): no run reads a declaration on it.
      A selection in bulk passes over voided rows, since it names none.
    """
    if activity_ids is None:
        return None
    parts = [x.strip() for x in activity_ids.split(",") if x.strip()]
    # Digit count first: int() of a very long string is itself an error, not a number.
    if not all(p.isascii() and p.isdigit() and len(p.lstrip("0")) <= 19
               and int(p) <= _MAX_ACTIVITY_ID for p in parts):
        raise HTTPException(status_code=400,
                            detail="activity_ids must be comma-separated integers")
    ids = sorted({int(p) for p in parts})
    if not ids:
        raise HTTPException(status_code=400,
                            detail="activity_ids names no activity — omit it to select in "
                                   "bulk, or list the ids to declare")
    found = {i for (i,) in db.query(ActivityRecord.id).filter(
        ActivityRecord.organisation_id == org_id, ActivityRecord.id.in_(ids))}
    missing = [i for i in ids if i not in found]
    if missing:
        _refuse(404, f"activity not found for this organisation: {missing[:50]} — "
                     f"nothing was updated", activity_ids=missing[:50],
                not_found=len(missing))
    _refuse_voided(db, org_id, ids)
    return ids


def _refuse_ids_excluded(ids: Optional[list], rows) -> None:
    """The second half of the all-or-nothing check, once the category/source_file
    selectors have also applied: an id of this organisation's that they exclude refuses
    the whole request (400), rather than updating fewer rows than were named."""
    if ids is None:
        return
    excluded = sorted(set(ids) - {a.id for a in rows})
    if excluded:
        _refuse(400, f"activity_ids {excluded[:50]} are not selected by the other "
                     f"selectors given — nothing was updated",
                activity_ids=excluded[:50], excluded=len(excluded))


@app.post("/activities/coverage_window")
def set_activity_coverage_window(
        coverage_start: str = Query(...), coverage_end: str = Query(...),
        activity_ids: Optional[str] = Query(None),
        category: Optional[str] = Query(None), source_file: Optional[str] = Query(None),
        principal: "Principal" = Depends(current_principal), db: Session = Depends(get_db)):
    """Declare the CONSUMPTION WINDOW a set of activities covers.

    A record carries a single `date`, so an invoice spanning 15 Dec - 15 Jan was
    attributed WHOLLY to whichever fiscal year that date fell in. With a window declared,
    a period-scoped run prorates the quantity by the overlapping share (inclusive calendar
    days, frozen onto the line) so the emissions land in the year they occurred.

    Select by explicit `activity_ids` (comma-separated), or in bulk by category and/or
    source_file; with no selector at all, every activity of the organisation, as before.
    Ids are how a legacy upload whose rows cover different windows is repaired row by
    row, and they are ALL OR NOTHING: an id that is not this organisation's activity is
    404, an empty list or one the category/source_file selectors exclude is 400, and in
    every case nothing is updated — a request never touches fewer rows than it named.

    The window is a preparer's judgement, so the authenticated principal that declared
    it is recorded on each row (`coverage_window_actor`, services/attribution.py).

    Compute the run again afterwards (POST /calculate/run): the window is part of the
    activity fingerprint, so an existing run becomes STALE rather than silently changing.
    """
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _parse_iso_date, _utcnow_iso
    org = principal.org
    cs, ce = _parse_iso_date(coverage_start), _parse_iso_date(coverage_end)
    if cs is None or ce is None:
        raise HTTPException(status_code=400,
                            detail="coverage_start and coverage_end must be ISO dates")
    if ce < cs:
        raise HTTPException(status_code=400,
                            detail="coverage_end must not precede coverage_start")
    q = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id, _live())
    ids = _named_activity_ids(db, org.id, activity_ids)
    if ids is not None:
        q = q.filter(ActivityRecord.id.in_(ids))
    if category:
        q = q.filter(_of_category(category))
    if source_file:
        q = q.filter(ActivityRecord.source_file == source_file)
    rows = q.all()
    _refuse_ids_excluded(ids, rows)
    who, now = actor_fields(principal), _utcnow_iso()
    for a in rows:
        a.coverage_start, a.coverage_end = cs.isoformat(), ce.isoformat()
        stamp_declaration(a, "coverage_window", who, now)
    declared = [a.id for a in rows]     # before the commit, after which each is read again
    db.commit()
    return {"updated": len(rows), "coverage_start": cs.isoformat(),
            "coverage_end": ce.isoformat(), "activity_ids": declared,
            "declared_by": who[0],
            "note": f"To apply it, {_RUN_AGAIN}: the window is part of the activity fingerprint, "
                    "so existing runs are now STALE rather than silently changed."}


@app.post("/activities/entity")
def attribute_activities_to_entity(entity_id: Optional[int] = Query(None),
                                   to_organisation: bool = Query(False),
                                   from_entity_id: Optional[int] = Query(None),
                                   activity_ids: Optional[str] = Query(None),
                                   category: Optional[str] = None,
                                   source_file: Optional[str] = None,
                                   principal: "Principal" = Depends(current_principal),
                                   db: Session = Depends(get_db)):
    """Attribute the organisation's activities to an entity (`entity_id`), or to the
    organisation itself (`to_organisation=true`), which counts them whole. One of the two is
    required. 404 for an entity that is not this organisation's, 409 for a withdrawn one.

    Every activity, or those a selector picks: `activity_ids` (all or nothing, as on every
    declaration), `category`, `source_file`, and `from_entity_id`, the activities attributed
    to that entity now.

    The attribution decides each activity's consolidation share, so it is a judgement and
    records the authenticated principal that made it (`entity_actor`)."""
    from .services import entity_withdrawal
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _utcnow_iso
    org = principal.org
    e = entity_withdrawal.target(db, org.id, entity_id, to_organisation)
    q = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id, _live())
    ids = _named_activity_ids(db, org.id, activity_ids)
    if ids is not None:
        q = q.filter(ActivityRecord.id.in_(ids))
    if from_entity_id is not None:
        q = q.filter(entity_withdrawal.attributed_to(db, org.id, from_entity_id))
    if category is not None:
        q = q.filter(_of_category(category))
    if source_file is not None:
        q = q.filter(ActivityRecord.source_file == source_file)
    rows = q.all()
    _refuse_ids_excluded(ids, rows)
    who, now = actor_fields(principal), _utcnow_iso()
    for a in rows:
        a.entity_id = e.id if e is not None else None
        stamp_declaration(a, "entity", who, now)
    db.commit()
    return {"updated": len(rows), "entity_id": entity_id, "declared_by": who[0],
            "note": f"To apply it, {_RUN_AGAIN}."}


@app.post("/activities/scope")
def declare_activity_scope(scope: str = Query(...),
                           activity_ids: Optional[str] = None,
                           category: Optional[str] = None,
                           source_file: Optional[str] = None,
                           principal: "Principal" = Depends(current_principal),
                           db: Session = Depends(get_db)):
    """Declare the GHG Protocol SCOPE a set of activities belongs to.

    `ActivityRecord.scope` has always been documented as an EXPLICIT PREPARER
    DECLARATION, and the calculation engine reads it first — but nothing could ever
    write it. There was no route, no ingestion column and no frontend field, so the
    declaration branch was unreachable and every category outside the ~28-key
    SCOPE_RULES table was classified `assumed_scope3`. A preparer whose categories
    all missed that table got Scope 1 = 0.0 and Scope 2 = 0.0, and the UK SECR
    renderer published both — plus the intensity ratio built on them — as
    disclosure-ready. This is the write path that was missing.

    PREPARER-DECLARED and never written by the engine, for the same reason
    `ghgp_category` and `series_key` are not: a derived value written here would be
    indistinguishable from a declaration on the next run (it is re-read as
    scope_source="explicit"), would drop the assumed-scope caveat from a run whose
    data had not changed, and would put the row permanently beyond the reach of a
    later SCOPE_RULES correction.

    `scope` is "1", "2", "3", or "unset" — the last clears the declaration and
    returns the rows to per-run derivation from their category, so a mis-declaration
    is correctable rather than frozen onto the row forever.

    Select by explicit ids, or in bulk by category and/or source_file — the same
    selectors /activities/series_key and /activities/crosswalk_chain use. Explicit ids
    are ALL OR NOTHING, as on every declaration (`_named_activity_ids`): one that is not
    this organisation's activity is 404, and nothing is updated.

    A declaration (and an `unset`) is a judgement, so it records the authenticated
    principal that made it (`scope_actor`, services/attribution.py).

    `warnings` names the first 50 lines the declaration leaves Scope 2 on a factor no run
    will price them with, or on one the automatic mapping bound and would now leave for a
    person to review, and `activities_warned` counts them. No binding is changed.
    """
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _utcnow_iso
    from .services.mapping_decision import bulk_binding_warnings
    org = principal.org
    _valid = ("1", "2", "3")
    _s = (scope or "").strip().lower()
    if _s == "unset":
        _value = None
    elif _s in _valid:
        _value = _s
    else:
        raise HTTPException(
            status_code=400,
            detail=f"scope must be one of {list(_valid)} (GHG Protocol scope), or "
                   f"'unset' to clear the declaration and derive the scope per run "
                   f"from the activity category")
    if not (activity_ids or category or source_file):
        raise HTTPException(
            status_code=400,
            detail="supply activity_ids, category or source_file — declaring one scope "
                   "across an entire organisation would assert a scope for activities "
                   "nobody screened")
    q = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id, _live())
    ids = _named_activity_ids(db, org.id, activity_ids)
    if ids is not None:
        q = q.filter(ActivityRecord.id.in_(ids))
    if category:
        q = q.filter(_of_category(category))
    if source_file:
        q = q.filter(ActivityRecord.source_file == source_file)
    rows = q.all()
    _refuse_ids_excluded(ids, rows)
    who, now = actor_fields(principal), _utcnow_iso()
    for a in rows:
        a.scope = _value
        stamp_declaration(a, "scope", who, now)
    # Asked before anything is written: SQLite has one writer, and this takes seconds over
    # thousands of different factors.
    warned = bulk_binding_warnings(db, rows)
    declared = [a.id for a in rows]     # before the commit, after which each is read again
    db.commit()
    return {"scope": _value, "activities_updated": len(rows),
            "activity_ids": declared, "declared_by": who[0], **warned,
            "note": f"To apply it, {_RUN_AGAIN}: the derived scope is frozen onto the "
                    "line items, never written back onto the activity, so the "
                    "declaration takes effect at the NEXT calculation and an existing "
                    "run is reported STALE rather than silently changed."}


# --- GHG Protocol Scope 3: the 15-category screen ----------------------------

@app.post("/scope3/declarations")
def upsert_scope3_declaration(
        request: Request,
        reporting_period_id: int = Query(...), category: int = Query(..., ge=1, le=15),
        status: str = Query(...),
        screening_estimate_tco2e: Optional[float] = None,
        materiality_threshold_pct: Optional[float] = None,
        screening_method: Optional[str] = None,
        criteria_json: Optional[str] = None,
        calculation_tools: Optional[str] = None,
        minimum_boundary_met: Optional[bool] = None,
        gross_exposure_total: Optional[float] = None,
        gross_exposure_currency: Optional[str] = None,
        screened_at: Optional[str] = None,
        temporal_basis: Optional[str] = None,
        body: Optional[Scope3DeclarationBody] = None,
        basis_units_sold: Optional[float] = None,
        basis_lifetime_years: Optional[float] = None,
        basis_per_unit_annual_co2e_kg: Optional[float] = None,
        principal: "Principal" = Depends(current_principal),
        db: Session = Depends(get_db)):
    """Declare one Scope 3 category for a reporting period.

    Excluding a category is a completeness judgement, so the declaration records the
    authenticated principal that made it (`declared_actor`). `declared_by` in the body is
    still accepted and stored, but it is SELF-ASSERTED — any credential can type any name
    — and nothing counts it as evidence of who decided.

    The evidence a status requires is enforced HERE, at the boundary — an
    unjustified exclusion is rejected rather than surfacing later as a blocker.

    `materiality_threshold_pct` is a percentage of the TOTAL SCREENED INVENTORY for
    the reporting period: Scope 1 + Scope 2 (location-based, measured from the run)
    plus, for each of the 15 Scope 3 categories, its computed figure when `included`,
    its declared `screening_estimate_tco2e` when `not_material`, and 0.0 when
    `not_applicable`. A `not_measured` or `undeclared` category leaves the denominator
    unresolvable, and the screen is then REFUSED rather than passed. The comparison
    itself (estimate vs threshold x denominator) is made at the disclosure gate, which
    is the first point where the whole screen and a run are both visible; see
    `app/services/ghgp.py` (MATERIALITY_DENOMINATOR) for the full rationale.
    """
    import json as _json
    from .models import Scope3CategoryDeclaration
    from .services.ghgp import (
        STORABLE_STATUSES, SEVEN_CRITERIA, is_boilerplate, GHGP_STANDARD_VERSION,
        temporal_bases_for, TEMPORAL_BASES,
        MIN_JUSTIFICATION_CHARS, MATERIALITY_DENOMINATOR_NOTE,
    )
    from .services.calc import _utcnow_iso
    from .services.attribution import actor_fields
    org = principal.org
    _reject_narrative_query_params(request, "justification", "method_description",
                                   "declared_by")
    justification = body.justification if body else None
    method_description = body.method_description if body else None
    declared_by = body.declared_by if body else None
    if status not in STORABLE_STATUSES:
        raise HTTPException(status_code=400,
                            detail=f"status must be one of {list(STORABLE_STATUSES)}")
    period = db.get(ReportingPeriod, reporting_period_id)
    if period is None or period.organisation_id != org.id:
        raise HTTPException(status_code=404, detail="reporting period not found for this organisation")
    screened_at = canonical_day(screened_at or None, "screened_at")    # none: today, below

    if status in ("not_applicable", "not_material", "not_measured") and is_boilerplate(justification):
        raise HTTPException(
            status_code=400,
            detail=f"excluding a category requires a real justification (>= "
                   f"{MIN_JUSTIFICATION_CHARS} chars, not boilerplate). 'We have not "
                   f"measured it' is a disclosure of incompleteness, not a justification.")
    if status == "included" and is_boilerplate(method_description):
        raise HTTPException(status_code=400,
                            detail="an INCLUDED category requires a method_description (ESRS AR 46(h))")
    # Read once, for every status: a not_material screen read `.get` off a string, a number
    # or a list and answered 500, and every other status stored one as its criteria.
    try:
        crit = _finite.loads_object("criteria_json", criteria_json)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if status == "not_material":
        if screening_estimate_tco2e is None or materiality_threshold_pct is None:
            raise HTTPException(status_code=400,
                                detail="NOT MATERIAL requires screening_estimate_tco2e and "
                                       "materiality_threshold_pct — it must be screened, not asserted")
        # The two numbers must be COMPARABLE. The DB constraints are only `>= 0` and
        # `0..100`, which inf satisfies, and an unusable number here would surface as a
        # refusal at disclosure time rather than at the boundary that accepted it.
        if not math.isfinite(screening_estimate_tco2e) or \
                not math.isfinite(materiality_threshold_pct):
            raise HTTPException(
                status_code=400,
                detail="screening_estimate_tco2e and materiality_threshold_pct must be "
                       "finite numbers — a threshold that cannot be compared is not a screen")
        # A 100% threshold admits the entire inventory as immaterial, so the comparison
        # can never refuse anything. Rejected here because it needs no denominator to
        # judge: it is the one value that disables the test outright.
        if materiality_threshold_pct >= 100.0:
            raise HTTPException(
                status_code=400,
                detail=f"materiality_threshold_pct of {materiality_threshold_pct:g}% admits "
                       f"the entire inventory as immaterial and so tests nothing — state "
                       f"the threshold actually applied. {MATERIALITY_DENOMINATOR_NOTE}")
        # The BINDING comparison (estimate vs threshold x denominator) is at the
        # disclosure gate, not here, and deliberately: the denominator spans all
        # fifteen categories and a run, so it does not exist while the preparer is
        # part-way through declaring the screen. Rejecting category 1 because
        # categories 2..15 are not declared yet would make a correct screen
        # un-enterable. What the boundary can do is state what the number means, so a
        # preparer screens against the right total instead of guessing at it.
        absent = [k for k in SEVEN_CRITERIA if (crit or {}).get(k) is None]
        if absent:
            raise HTTPException(status_code=400,
                                detail=f"NOT MATERIAL must be screened against all seven relevance "
                                       f"criteria; missing/null: {absent}")
    # Every status stores both numbers, so every status checks them as the database's
    # constraints read them (ck_s3decl_est_nonneg, ck_s3decl_thresh), and finite: an
    # INCLUDED category's inf estimate was stored and served nowhere again.
    _finite.number("screening_estimate_tco2e", screening_estimate_tco2e, low=0)
    _finite.number("materiality_threshold_pct", materiality_threshold_pct, low=0, high=100)

    now = _utcnow_iso()
    d = db.query(Scope3CategoryDeclaration).filter(
        Scope3CategoryDeclaration.organisation_id == org.id,
        Scope3CategoryDeclaration.reporting_period_id == reporting_period_id,
        Scope3CategoryDeclaration.category == category).first()
    if d is None:
        d = Scope3CategoryDeclaration(organisation_id=org.id,
                                      reporting_period_id=reporting_period_id,
                                      category=category, created_at=now)
        db.add(d)
    d.status = status
    d.justification = justification
    d.screening_estimate_tco2e = screening_estimate_tco2e
    d.materiality_threshold_pct = materiality_threshold_pct
    d.screening_method = screening_method
    d.criteria = _json.dumps(crit) if crit is not None else None
    d.method_description = method_description
    d.calculation_tools = calculation_tools
    d.minimum_boundary_met = minimum_boundary_met
    if gross_exposure_total is not None and (
            not math.isfinite(gross_exposure_total) or gross_exposure_total <= 0):
        raise HTTPException(status_code=400,
                            detail="gross_exposure_total must be a finite number > 0")
    # --- Temporal basis (Cats 2/11/12) ---------------------------------------------
    # Validated at the boundary against the CATEGORY'S OWN vocabulary: a Cat 11 lifetime
    # token is not offerable on Cat 2, where a conforming figure has no lifetime at all.
    _vocab = temporal_bases_for(category)
    if temporal_basis is not None:
        if not _vocab:
            raise HTTPException(
                status_code=400,
                detail=f"category {category} has no temporal_basis vocabulary — the field "
                       f"applies only to categories {sorted(TEMPORAL_BASES)}")
        if temporal_basis not in _vocab:
            raise HTTPException(
                status_code=400,
                detail=f"unknown temporal_basis '{temporal_basis}' for category {category}; "
                       f"expected one of {sorted(_vocab)}")
    _entails = bool(temporal_basis and _vocab.get(temporal_basis, (0, 0, 0))[1])
    _nums = {"basis_units_sold": basis_units_sold,
             "basis_lifetime_years": basis_lifetime_years,
             "basis_per_unit_annual_co2e_kg": basis_per_unit_annual_co2e_kg}
    for _k, _v in _nums.items():
        if _v is None:
            continue
        if not math.isfinite(_v) or _v <= 0:
            raise HTTPException(status_code=400,
                                detail=f"{_k} must be a finite number > 0")
        if not _entails:
            # Mirrors ck_s3decl_basis_entailment: these numbers mean nothing except as
            # the arithmetic claim `sold_units_full_lifetime` makes, so accepting them
            # elsewhere would store an unverifiable, unused assertion.
            raise HTTPException(
                status_code=400,
                detail=f"{_k} is only meaningful with temporal_basis "
                       f"'sold_units_full_lifetime'")
    d.temporal_basis = temporal_basis
    d.basis_units_sold = basis_units_sold
    d.basis_lifetime_years = basis_lifetime_years
    d.basis_per_unit_annual_co2e_kg = basis_per_unit_annual_co2e_kg
    d.gross_exposure_total = gross_exposure_total
    d.gross_exposure_currency = gross_exposure_currency
    d.screened_at = screened_at or now[:10]
    d.declared_by = declared_by
    d.declared_actor, d.declared_actor_user_id = actor_fields(principal)
    d.standard_version = GHGP_STANDARD_VERSION
    d.updated_at = now
    db.commit(); db.refresh(d)
    return {"id": d.id, "category": d.category, "status": d.status,
            # Stated back on every immateriality screen, at the moment the preparer
            # commits to the number. The field shipped with no defined denominator at
            # all, so a 1.0 could mean 1% of three different totals.
            "materiality_denominator": (MATERIALITY_DENOMINATOR_NOTE
                                        if d.status == "not_material" else None),
            "note": "To freeze this screen onto a run, compute the period again (POST "
                    f"/calculate/run with reporting_period_id={reporting_period_id} and the "
                    "run's gwp_set)."}


@app.post("/activities/ghgp-categories")
def bulk_assign_ghgp_category(category: Optional[str] = None,
                              ghgp_category: int = Query(..., ge=1, le=15),
                              subcategory: Optional[str] = None,
                              activity_ids: Optional[str] = Query(None),
                              principal: "Principal" = Depends(current_principal),
                              db: Session = Depends(get_db)):
    """Assign a GHGP Scope 3 category to the activities `activity_ids` names (all or nothing,
    as on every declaration), or to every one of a free-text `category`; one of the two is
    required, and together they narrow. So `unassigned` Scope 3 lines can be resolved without
    re-uploading, and without moving the lines of the same activity that have a category.

    The category decides which Scope 3 line a figure is disclosed under, so it is a
    judgement and records the authenticated principal that made it
    (`ghgp_category_actor`, services/attribution.py)."""
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _utcnow_iso
    org = principal.org
    if category is None and activity_ids is None:
        _refuse(400, "name the activities to categorise: activity_ids, category, or both")
    q = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id, _live())
    ids = _named_activity_ids(db, org.id, activity_ids)
    if ids is not None:
        q = q.filter(ActivityRecord.id.in_(ids))
    if category is not None:
        q = q.filter(_of_category(category))
    if subcategory is not None:
        q = q.filter(ActivityRecord.subcategory == subcategory)
    rows = q.all()
    _refuse_ids_excluded(ids, rows)
    who, now = actor_fields(principal), _utcnow_iso()
    for a in rows:
        a.ghgp_category = ghgp_category
        stamp_declaration(a, "ghgp_category", who, now)
    db.commit()
    return {"updated": len(rows), "category": category, "activity_ids": ids,
            "ghgp_category": ghgp_category, "declared_by": who[0],
            "note": f"To apply it, {_RUN_AGAIN}."}


@app.get("/reports/scope3_inventory")
def get_scope3_inventory(run_id: Optional[DbInt] = None,
                         org: Organisation = Depends(current_org),
                         db: Session = Depends(get_db)):
    """The 15-category Scope 3 inventory + completeness statement (ESRS AR 46(i))."""
    return JSONResponse(_report("scope3_inventory", db, org, run_id=run_id))


@app.get("/reports/ecovadis")
def get_ecovadis_readiness(run_id: Optional[DbInt] = None,
                           baseline_run_id: Optional[DbInt] = None,
                           intensity_denominator: Optional[float] = None,
                           intensity_denominator_period_days: Optional[DbInt] = None,
                           denominator_unit: str = "revenue",
                           has_environmental_policy: bool = False,
                           iso_14001_certified: bool = False,
                           published_sustainability_report: bool = False,
                           org: Organisation = Depends(current_org),
                           db: Session = Depends(get_db)):
    """EcoVadis Environment-theme readiness: evidence pack + gap list.

    NOT a score or medal (only EcoVadis issues those) and NOT the Labour/Ethics/
    Procurement themes. Policy/ISO-14001/report flags, and a target's sbti_validated, are
    self-attested.

    `intensity_denominator_period_days` is the span the denominator covers. The intensity
    gate has always required it and this route never took it, so a report given a
    denominator was blocked on an input nothing could send.
    """
    return JSONResponse(with_guidance(_report(
        "ecovadis", db, org, run_id=run_id, baseline_run_id=baseline_run_id,
        intensity_denominator=intensity_denominator,
        intensity_denominator_period_days=intensity_denominator_period_days,
        denominator_unit=denominator_unit,
        has_environmental_policy=has_environmental_policy,
        iso_14001_certified=iso_14001_certified,
        published_sustainability_report=published_sustainability_report)))


@app.get("/reports/sfdr_pai")
def get_sfdr_pai_report(portfolio_value_millions: Optional[float] = None,
                        include_scope3: bool = True,
                        portfolio_value_currency: str = "EUR",
                        fx_year: Optional[DbInt] = None,
                        org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """PAI 1/2/3 over the PCAF portfolio.

    ``portfolio_value_currency`` is the currency of ``portfolio_value_millions``: PAI 2 is
    stated per EUR million, so a non-EUR value needs a loaded FX rate (``fx_year`` picks
    the rate year; the portfolio's latest as-of year is used otherwise). Without one the
    indicator is refused, never relabelled as EUR.
    """
    return JSONResponse(with_guidance(_report(
        "sfdr_pai", db, org, portfolio_value_millions=portfolio_value_millions,
        include_scope3=include_scope3, portfolio_value_currency=portfolio_value_currency,
        fx_year=fx_year)))


# --- Nature (TNFD LEAP + SBTN) -----------------------------------------------

@app.post("/nature/sites")
def create_nature_site(name: str = Query(...), country: Optional[str] = None,
                       biome: Optional[str] = None, latitude: Optional[float] = None,
                       longitude: Optional[float] = None, area_hectares: float = 0.0,
                       in_protected_area: bool = False, in_kba: bool = False,
                       water_stress: str = "unknown",
                       org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import NatureSite
    from .services.nature import WATER_STRESS_LEVELS
    from .services.calc import _utcnow_iso
    if water_stress not in WATER_STRESS_LEVELS:
        raise HTTPException(status_code=400,
                            detail=f"water_stress must be one of {list(WATER_STRESS_LEVELS)}")
    if not math.isfinite(area_hectares) or area_hectares < 0:
        raise HTTPException(status_code=400, detail="area_hectares must be finite >= 0")
    if latitude is not None and (not math.isfinite(latitude) or not -90 <= latitude <= 90):
        raise HTTPException(status_code=400, detail="latitude must be finite in [-90, 90]")
    if longitude is not None and (not math.isfinite(longitude) or not -180 <= longitude <= 180):
        raise HTTPException(status_code=400, detail="longitude must be finite in [-180, 180]")
    s = NatureSite(organisation_id=org.id, name=name, country=country, biome=biome,
                   latitude=latitude, longitude=longitude, area_hectares=area_hectares,
                   in_protected_area=in_protected_area, in_kba=in_kba,
                   water_stress=water_stress, created_at=_utcnow_iso())
    db.add(s); db.commit(); db.refresh(s)
    return {"id": s.id, "name": s.name, "water_stress": s.water_stress}


def _own_site(db: Session, org: Organisation, site_id: int):
    from .models import NatureSite
    s = db.query(NatureSite).filter(NatureSite.id == site_id,
                                    NatureSite.organisation_id == org.id).first()
    if s is None:
        raise HTTPException(status_code=404, detail="nature site not found for this organisation")
    return s


@app.post("/nature/sites/{site_id}/impacts")
def add_nature_impact(site_id: int, request: Request, kind: str = Query(...),
                      driver: str = Query(...), materiality: str = "low",
                      metric_value: Optional[float] = None, metric_unit: Optional[str] = None,
                      body: Optional[NatureImpactBody] = None,
                      org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import NatureImpactDependency
    _reject_narrative_query_params(request, "description")
    description = body.description if body else None
    from .services.nature import valid_driver, MATERIALITY, IMPACT_DRIVERS, DEPENDENCY_SERVICES
    s = _own_site(db, org, site_id)
    if kind not in ("impact", "dependency"):
        raise HTTPException(status_code=400, detail="kind must be 'impact' or 'dependency'")
    if not valid_driver(kind, driver):
        allowed = IMPACT_DRIVERS if kind == "impact" else DEPENDENCY_SERVICES
        raise HTTPException(status_code=400,
                            detail=f"driver for a {kind} must be one of {list(allowed)}")
    if materiality not in MATERIALITY:
        raise HTTPException(status_code=400, detail=f"materiality must be one of {list(MATERIALITY)}")
    if metric_value is not None and not math.isfinite(metric_value):
        raise HTTPException(status_code=400, detail="metric_value must be a finite number")
    it = NatureImpactDependency(site_id=s.id, kind=kind, driver=driver, materiality=materiality,
                                description=description, metric_value=metric_value,
                                metric_unit=metric_unit)
    db.add(it); db.commit(); db.refresh(it)
    return {"id": it.id, "site_id": s.id, "kind": it.kind, "driver": it.driver}


@app.post("/nature/targets")
def create_nature_target(realm: str = Query(...), name: str = Query(...),
                         baseline_value: float = Query(...), baseline_unit: str = Query(...),
                         target_value: float = Query(...), target_year: int = Query(...),
                         baseline_year: Optional[int] = None, validated: bool = False,
                         org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import NatureTarget
    from .services.nature import REALMS
    from .services.calc import _utcnow_iso
    if realm not in REALMS:
        raise HTTPException(status_code=400, detail=f"realm must be one of {list(REALMS)}")
    for nm, v in (("baseline_value", baseline_value), ("target_value", target_value)):
        if not math.isfinite(v):
            raise HTTPException(status_code=400, detail=f"{nm} must be a finite number")
    if not 2000 <= target_year <= 2100:
        raise HTTPException(status_code=400, detail="target_year must be in [2000, 2100]")
    t = NatureTarget(organisation_id=org.id, realm=realm, name=name,
                     baseline_value=baseline_value, baseline_unit=baseline_unit,
                     baseline_year=baseline_year, target_value=target_value,
                     target_year=target_year, validated=validated, created_at=_utcnow_iso())
    db.add(t); db.commit(); db.refresh(t)
    return {"id": t.id, "realm": t.realm, "name": t.name}


@app.get("/reports/tnfd")
def get_tnfd_report(org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("tnfd", db, org)))


@app.get("/reports/sbtn")
def get_sbtn_report(org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("sbtn", db, org)))


@app.post("/assurance/engagements")
def create_engagement(request: Request, run_id: int = Query(...),
                      standard: str = Query(...), level: str = Query(...),
                      period_label: Optional[str] = None, materiality_pct: float = 5.0,
                      body: Optional[EngagementBody] = None,
                      org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import AssuranceEngagement, CalculationRun
    _reject_narrative_query_params(request, "assuror_name")
    assuror_name = body.assuror_name if body else None
    from .services.calc import _utcnow_iso
    from .services.assurance_standards import (
        VALID_STANDARDS, standard_permitted, run_period_start,
    )
    if standard not in VALID_STANDARDS:
        raise HTTPException(status_code=400, detail="standard must be ISAE_3410|ISO_14064_3|ISSA_5000")
    if level not in ("limited", "reasonable"):
        raise HTTPException(status_code=400, detail="level must be limited|reasonable")
    if not (0 < materiality_pct <= 100):
        raise HTTPException(status_code=400, detail="materiality_pct must be in (0, 100]")
    run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                          CalculationRun.organisation_id == org.id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run_id not found for this organisation")
    # ISAE 3410 is withdrawn with effect from 2026-12-15 and cannot govern a period
    # beginning on or after it. Checked against the run's OWN period, not today: an
    # engagement over FY2025 remains an ISAE 3410 engagement whenever it is opened.
    # An unknown period warns rather than refuses — most runs are not period-scoped,
    # and blocking them all would be a far larger error than the one being prevented.
    period_start = run_period_start(db, run)
    verdict = standard_permitted(standard, period_start)
    if not verdict["permitted"]:
        raise HTTPException(status_code=400, detail=verdict["reason"])
    eng = AssuranceEngagement(organisation_id=org.id, run_id=run_id, standard=standard,
                              level=level, assuror_name=assuror_name,
                              period_label=period_label, materiality_pct=materiality_pct,
                              status="planned", created_at=_utcnow_iso())
    db.add(eng); db.commit(); db.refresh(eng)
    out = {"id": eng.id, "run_id": run_id, "standard": standard, "level": level}
    if verdict.get("warning"):
        out["warning"] = verdict["warning"]
    return out


def _own_engagement(db: Session, org: Organisation, engagement_id: int):
    from .models import AssuranceEngagement
    eng = db.query(AssuranceEngagement).filter(
        AssuranceEngagement.id == engagement_id,
        AssuranceEngagement.organisation_id == org.id).first()
    if eng is None:
        raise HTTPException(status_code=404, detail="engagement not found for this organisation")
    return eng


@app.post("/assurance/engagements/{engagement_id}/findings")
def add_finding(engagement_id: int, request: Request,
                body: Optional[FindingBody] = None,
                severity: str = Query(...), line_item_id: Optional[int] = None,
                principal: "Principal" = Depends(current_principal),
                db: Session = Depends(get_db)):
    """Record an assurance finding.

    The assuror holds only a read-only engagement token, so a finding — and its SEVERITY,
    which decides whether an unqualified opinion is permitted — is entered by a tenant
    credential. It names which one, for the same reason the opinion does.
    """
    from .models import AssuranceFinding, EmissionLineItem
    from .services.attribution import actor_fields
    org = principal.org
    _reject_narrative_query_params(request, "description")
    description = _require_body(body, "description").description
    from .services.calc import _utcnow_iso
    eng = _own_engagement(db, org, engagement_id)
    if eng.status == "concluded":
        raise HTTPException(status_code=409, detail="engagement is concluded; reopen not supported")
    if severity not in ("observation", "minor", "material"):
        raise HTTPException(status_code=400, detail="severity must be observation|minor|material")
    if line_item_id is not None:
        li = db.query(EmissionLineItem).filter(EmissionLineItem.id == line_item_id,
                                               EmissionLineItem.run_id == eng.run_id).first()
        if li is None:
            raise HTTPException(status_code=404, detail="line_item_id not in this engagement's run")
    if eng.status == "planned":
        eng.status = "in_progress"
    f = AssuranceFinding(engagement_id=eng.id, line_item_id=line_item_id, severity=severity,
                         description=description, status="open", created_at=_utcnow_iso())
    f.raised_actor, f.raised_actor_user_id = actor_fields(principal)
    db.add(f); db.commit(); db.refresh(f)
    return {"id": f.id, "severity": f.severity, "status": f.status,
            "raised_by": f.raised_actor}


@app.post("/assurance/findings/{finding_id}/resolve")
def resolve_finding(finding_id: int, request: Request,
                    body: Optional[ResolveFindingBody] = None,
                    principal: "Principal" = Depends(current_principal),
                    db: Session = Depends(get_db)):
    """Answer an assuror's finding. A judgement the assuror relies on, so it names its
    principal and its time — a resolution carried neither."""
    from .models import AssuranceFinding, AssuranceEngagement
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    org = principal.org
    _reject_narrative_query_params(request, "resolution_note")
    resolution_note = _require_body(body, "resolution_note").resolution_note
    row = db.query(AssuranceFinding, AssuranceEngagement).join(
        AssuranceEngagement, AssuranceEngagement.id == AssuranceFinding.engagement_id)\
        .filter(AssuranceFinding.id == finding_id,
                AssuranceEngagement.organisation_id == org.id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="finding not found for this organisation")
    f, eng = row
    # A concluded engagement's findings ledger is frozen — mutating it after the
    # opinion is issued would silently doctor the audit trail behind it.
    if eng.status == "concluded":
        raise HTTPException(status_code=409, detail="engagement is concluded; findings are frozen")
    f.status = "resolved"; f.resolution_note = resolution_note
    f.resolved_actor, f.resolved_actor_user_id = actor_fields(principal)
    f.resolved_at = _utcnow_iso()
    db.commit()
    return {"id": f.id, "status": f.status, "resolved_by": f.resolved_actor,
            "resolved_at": f.resolved_at}


@app.post("/assurance/engagements/{engagement_id}/conclude")
def conclude_engagement(engagement_id: int, request: Request,
                        opinion: str = Query(...),
                        body: Optional[ConcludeBody] = None,
                        principal: "Principal" = Depends(current_principal),
                        db: Session = Depends(get_db)):
    """Enter the assurance opinion.

    The assuror holds only a read-only engagement token, so the opinion is always entered
    by a TENANT credential. That is the reason it must name which one: `assuror_name` is
    free text, and the authenticated principal is the only verifiable record of who put
    an opinion on the file.
    """
    from .models import CalculationRun, AssuranceFinding
    from .services.attribution import actor_fields
    org = principal.org
    _reject_narrative_query_params(request, "opinion_note")
    opinion_note = body.opinion_note if body else None
    from .services.assurance import readiness_assessment
    from .services.calc import _utcnow_iso
    eng = _own_engagement(db, org, engagement_id)
    if opinion not in ("unqualified", "qualified", "adverse", "disclaimer"):
        raise HTTPException(status_code=400, detail="opinion must be unqualified|qualified|adverse|disclaimer")
    if eng.status == "concluded":
        raise HTTPException(status_code=409, detail="engagement already concluded")
    import json as _json
    run = db.get(CalculationRun, eng.run_id)
    readiness = readiness_assessment(db, run)
    # An unqualified conclusion cannot overstate the assurance obtained.
    if opinion == "unqualified":
        open_material = db.query(AssuranceFinding).filter(
            AssuranceFinding.engagement_id == eng.id,
            AssuranceFinding.status == "open",
            AssuranceFinding.severity == "material").count()
        if not readiness["ready"] or open_material:
            raise HTTPException(status_code=409,
                                detail="cannot issue unqualified: readiness checklist "
                                       "failing and/or open material findings — use "
                                       "qualified/adverse/disclaimer")
    eng.status = "concluded"; eng.opinion = opinion; eng.opinion_note = opinion_note
    eng.concluded_at = _utcnow_iso()
    eng.concluded_actor, eng.concluded_actor_user_id = actor_fields(principal)
    eng.readiness_snapshot = _json.dumps(readiness)   # freeze the checklist as-issued
    db.commit()
    return {"id": eng.id, "opinion": opinion, "status": eng.status,
            "concluded_by": eng.concluded_actor}


def _assuror_valid_days(request: Request) -> int:
    """`valid_days` as a whole number of days in 1..ASSUROR_TOKEN_MAX_DAYS, else a 400.

    Read from the raw query string rather than typed as `int`: FastAPI would answer a
    non-integer with a 422 and take the last of a repeated parameter silently. Anything
    that is not exactly one ASCII integer in range is refused with the same 400.
    """
    import re
    from .services.assurance import ASSUROR_TOKEN_DEFAULT_DAYS, ASSUROR_TOKEN_MAX_DAYS
    raw = request.query_params.getlist("valid_days")
    if not raw:
        return ASSUROR_TOKEN_DEFAULT_DAYS
    if len(raw) == 1 and re.fullmatch(r"[0-9]{1,9}", raw[0]) \
            and 1 <= int(raw[0]) <= ASSUROR_TOKEN_MAX_DAYS:
        return int(raw[0])
    raise HTTPException(
        status_code=400,
        detail=(f"valid_days must be a whole number of days from 1 to "
                f"{ASSUROR_TOKEN_MAX_DAYS}; omit it for the default of "
                f"{ASSUROR_TOKEN_DEFAULT_DAYS}"))


@app.post("/assurance/engagements/{engagement_id}/grant_access")
def grant_assurance_access(engagement_id: int, request: Request,
                           valid_days: Optional[str] = Query(
                               None, description="days until the token expires, 1-365; "
                                                 "default 180"),
                           principal: "Principal" = Depends(require_tenant_admin),
                           db: Session = Depends(get_db)):
    """Mint a read-only token so an external assuror can view the engagement +
    the run's lineage WITHOUT an org key.

    TENANT ADMIN, NOT MERELY WRITE. The response IS a credential, and minting one
    overwrites `access_token_hash`, so the assuror's existing token stops working at once.
    Gated on `current_org`, a member's write token could do both: hand itself a reader
    for the engagement, and silently cut the assuror off mid-engagement. Pinned by
    `tests/test_credential_emitters.py`.

    THE TOKEN EXPIRES. It used to die only when re-minted or when the organisation key
    was revoked. It now carries an absolute expiry, `valid_days` after the grant (default
    180, at most 365), and once the engagement is concluded it stops at the earlier of
    that and the end of the final-file assembly period (`services.assurance
    .assuror_access`, ISSA 5000 A180). Re-granting mints a new token with a new expiry.
    To end the token WITHOUT minting another, use `revoke_access`; a grant after a
    revocation issues a new token and clears the revocation record.

    A token that would be expired the moment it is minted is REFUSED (409) and the
    current one is left as it is: after the assembly period of a concluded engagement,
    a new token could not read anything, and minting it would still cut off the old one.
    A revocation is left in place the same way.

    THE GRANT NAMES ITS PRINCIPAL (`actor_fields`), as the revocation and the opinion do:
    issuing a credential to an outside party is the act the file most needs to attribute.
    A re-grant replaces it with the time; a refused grant changes neither.
    `assuror_access` serves it as `granted_by`.
    """
    import secrets
    from datetime import timedelta as _td
    from .services.assurance import FINAL_FILE_ASSEMBLY_DAYS, assuror_access
    from .services.attribution import actor_fields
    from .services.calc import utcnow
    org = principal.org
    days = _assuror_valid_days(request)
    eng = _own_engagement(db, org, engagement_id)
    token = secrets.token_urlsafe(32)
    now = utcnow()
    eng.access_token_hash = _hash_key(token)
    eng.access_granted_at = now.isoformat()
    eng.access_granted_actor, eng.access_granted_actor_user_id = actor_fields(principal)
    eng.access_token_expires_at = (now + _td(days=days)).isoformat()
    # The new token is not revoked: a revocation record left beside it would refuse it.
    eng.access_revoked_at = eng.access_revoked_actor = None
    eng.access_revoked_actor_user_id = None
    access = assuror_access(eng)
    if access["status"] != "live":
        db.rollback()                           # the current token is left untouched
        raise HTTPException(
            status_code=409,
            detail=(f"engagement concluded at {eng.concluded_at}; assuror access ends "
                    f"{FINAL_FILE_ASSEMBLY_DAYS} days after conclusion (the final-file "
                    f"assembly period, ISSA 5000 A180), so a new token could read "
                    f"nothing"))
    db.commit()
    return {"engagement_id": eng.id, "assurance_token": token,
            "granted_at": access["granted_at"], "granted_by": access["granted_by"],
            "expires_at": access["expires_at"],
            "effective_expires_at": access["effective_expires_at"],
            "note": ("Read-only. Provide as X-Assurance-Token. Shown once. Stops working "
                     "at effective_expires_at; grant again to replace it, or revoke "
                     "access to end it without a replacement.")}


@app.post("/assurance/engagements/{engagement_id}/revoke_access")
def revoke_assurance_access(engagement_id: int,
                            principal: "Principal" = Depends(require_tenant_admin),
                            db: Session = Depends(get_db)):
    """End the assuror's token NOW, without minting another.

    Before this, the token ended only at its expiry (up to 60 days past conclusion) or
    when `grant_access` overwrote it, which ISSUES A NEW LIVE TOKEN. A tenant whose
    assuror's token leaked, or whose engagement ended early, had to mint a credential it
    did not want or wait.

    TENANT ADMIN, the same gate as `grant_access`: cutting the assuror off decides who may
    read this engagement. The response carries NO token material.

    The hash is cleared, so the credential is destroyed rather than flagged, and the
    revocation is recorded on the engagement: when, and the authenticated principal that
    did it (`actor_fields`), as the opinion records who entered it. `assuror_access`
    then reports `status: "revoked"`, and `_engagement_for_reader` admits only "live".

    NOTHING LIVE IS A 200, NOT A 409. The caller asked that no live token remain, and none
    does: a retry after a lost response, or a revoke-everything script run in an
    incident, must not read as a failure. `POST /tokens/{id}/revoke` answers the same
    way. It cannot be read as "a token was live": `ended_a_live_token` is false, and
    `assuror_access` is the state as it already was — None (never granted), expired, or
    the EARLIER revocation with its own time and actor, which a second call never
    overwrites. An expired token is left expired, not relabelled revoked.

    The write is conditional on no revocation being recorded, so of two concurrent
    revokes exactly one records itself; the other reports what it found.

    Another tenant's engagement and a nonexistent one answer the same 404.
    """
    from .models import AssuranceEngagement
    from .services.assurance import assuror_access
    from .services.attribution import actor_fields
    from .services.calc import utcnow
    eng = _own_engagement(db, principal.org, engagement_id)
    before = assuror_access(eng)
    ended = False
    if before is not None and before["status"] == "live":
        actor, actor_user_id = actor_fields(principal)
        ended = db.query(AssuranceEngagement).filter(
            AssuranceEngagement.id == eng.id,
            AssuranceEngagement.access_revoked_at.is_(None),
        ).update({AssuranceEngagement.access_token_hash: None,
                  AssuranceEngagement.access_revoked_at: utcnow().isoformat(),
                  AssuranceEngagement.access_revoked_actor: actor,
                  AssuranceEngagement.access_revoked_actor_user_id: actor_user_id},
                 synchronize_session=False) == 1
        db.commit()
        db.refresh(eng)
    return {"engagement_id": eng.id, "ended_a_live_token": ended,
            "assuror_access": assuror_access(eng),
            "note": ("The assuror's token was live and is now revoked; it stops at once. "
                     "Grant access again to issue a new one." if ended else
                     "No live assuror token: nothing was changed. assuror_access is the "
                     "state it was already in.")}


def _engagement_for_reader(db: Session, engagement_id: int,
                           x_api_key: Optional[str], x_assurance_token: Optional[str]):
    """Resolve an engagement for either the owning org (X-API-Key) or an
    assuror holding the engagement's read-only token (X-Assurance-Token).

    The owner path goes through `_resolve_principal`, the one place a credential becomes
    a principal. It used to look the org up by `api_key_hash` itself, which did two
    things wrong at once: it never checked `api_key_revoked`, so a key the tenant had
    revoked as a kill switch still read the engagement and its lineage; and it knew only
    the org key, so a read token issued to the tenant's own auditor user — the credential
    `POST /tokens` exists to provide instead of the org key — was refused its own
    engagement. Every credential type now gets the same revocation, expiry, suspension
    and tenant checks here as on every other route.

    WHO GETS WHICH REFUSAL. A caller with no live credential (none, a dead X-API-Key,
    or only an X-Assurance-Token that does not admit) gets ONE 401 whether the id exists
    or not, so it cannot enumerate engagement ids. A LIVE X-API-Key is not a credential
    failure: for another tenant's engagement and for a missing id alike it gets the 404
    every other route gives (`_own_engagement`'s, one body for both), never a 401 that
    tells a client holding a working key to sign in again.
    """
    import hmac
    from .models import AssuranceEngagement
    from .services.assurance import assuror_access
    eng = db.get(AssuranceEngagement, engagement_id) if engagement_id is not None else None
    if eng is not None:
        # The assuror's token is a credential this tenant issued, so it dies with the
        # tenant's kill switch like every other one (`organisation_accepts_credentials`),
        # it EXPIRES (`assuror_access`: its stored expiry, shortened by conclusion), and
        # the tenant can REVOKE it (`revoke_access`). Its state is read here, when the
        # token is used, as `_resolve_principal` reads an API token's, and only "live" is
        # admitted: a state this check does not know refuses. Refused for any reason, it
        # falls through to the one 401 below: unlike an API token's "expired at ..."
        # 401, a dead assuror token must not tell a real engagement id from an unknown one.
        if x_assurance_token and eng.access_token_hash and \
                hmac.compare_digest(_hash_key(x_assurance_token), eng.access_token_hash) \
                and (assuror_access(eng) or {}).get("status") == "live" \
                and organisation_accepts_credentials(
                    db.get(Organisation, eng.organisation_id)):
            # Not current_org's path, so bind the tenant here too — otherwise the log
            # line for an external assuror's read says nothing about whose data it read.
            _bind_tenant(eng.organisation_id)
            return eng, "assuror"
    if x_api_key:
        # `_resolve_principal`'s own 401s say WHY (revoked, expired, suspended). They are
        # swallowed into the one 401 below, so a dead credential is answered exactly as
        # no credential is, for a real id and an unknown one alike. Only a LIVE key gets
        # past this, and it gets the same 404 for another tenant's id and a missing one.
        try:
            principal = _resolve_principal(x_api_key, db)
        except HTTPException:
            principal = None
        if principal is not None:
            if eng is not None and principal.org.id == eng.organisation_id:
                return eng, "owner"
            raise HTTPException(status_code=404,
                                detail="engagement not found for this organisation")
    raise HTTPException(status_code=401, detail="valid X-API-Key (owner) or X-Assurance-Token required")


def _reader_response(db: Session, eng, role: str, body, headers=None) -> JSONResponse:
    """THE ONE WAY a route that admits the assuror (`_engagement_for_reader`) answers.

    The owning tenant's credentials read every actor as recorded (`user:<email>`), and
    the body goes out exactly as built. Every other reader, the external assuror and any
    role this does not know, reads it through `services.assurance.assuror_body`: each
    actor reduced to a role, never an email (the product owner's decision of 9 December
    2026). Pinned by `tests/test_assuror_sees_role_only.py`, which also pins the set of
    routes that admit the assuror, so a new one cannot answer around this.
    """
    if role != "owner":
        from .services.assurance import assuror_body
        body = assuror_body(db, eng.organisation_id, body)
    return JSONResponse(body, headers=headers)


@app.get("/assurance/engagements/{engagement_id}")
def get_engagement(engagement_id: int, x_api_key: Optional[str] = Header(None),
                   x_assurance_token: Optional[str] = Header(None),
                   db: Session = Depends(get_db)):
    from .services.assurance import engagement_view
    eng, role = _engagement_for_reader(db, engagement_id, x_api_key, x_assurance_token)
    return _reader_response(db, eng, role, engagement_view(
        db, eng, include_owner_fields=(role == "owner")))


@app.get("/assurance/engagements/{engagement_id}/lineage")
def get_engagement_lineage(engagement_id: int, request: Request,
                           limit: Optional[int] = None, offset: Optional[int] = None,
                           x_api_key: Optional[str] = Header(None),
                           x_assurance_token: Optional[str] = Header(None),
                           db: Session = Depends(get_db)):
    """The run's frozen lineage, readable by the assuror via the engagement token.

    PAGINATED (default 100 line items). This is the response measured at 65.5 MB with a
    746 MB RSS peak: it serialised every line item of the run into one body, and the
    assuror — the one caller guaranteed to open it on a large inventory — was the one who
    paid for it. `page.has_more` and `Link: rel="next"` walk the rest.

    The assuror reads who made each declaration a line rests on (`detail.declared_by`)
    as a role, through `_reader_response`, like every other actor it is shown.
    """
    from .models import EmissionLineItem, CalculationRun
    from .services.dates import date_note
    from .services.frozen import line_detail, parse_detail
    from .services.pagination import next_link_headers, page_block, page_of_query
    eng, role = _engagement_for_reader(db, engagement_id, x_api_key, x_assurance_token)
    run = db.get(CalculationRun, eng.run_id)
    limit, offset = _page_args(limit, offset)
    page = page_of_query(db.query(EmissionLineItem, ActivityRecord)
                         .join(ActivityRecord,
                               ActivityRecord.id == EmissionLineItem.activity_id)
                         .filter(EmissionLineItem.run_id == run.id)
                         .order_by(EmissionLineItem.id), limit, offset)
    body = {
        "engagement_id": eng.id, "run_id": run.id,
        "page": page_block(page, limit, offset),
        "line_items": [{
            "id": li.id, "scope": li.scope, "method": li.method, "co2e": li.co2e,
            **line_detail(li.details),
            "activity": {"id": a.id, "date": a.date, "category": a.category,
                         "quantity": a.quantity, "unit": a.unit, "source_file": a.source_file,
                         "voided_at": a.voided_at,
                         **date_note(a.date, parse_detail(li.details))},
        } for li, a in page["rows"]],
    }
    return _reader_response(db, eng, role, body, headers=next_link_headers(request, page))


def _csv_str(value) -> str:
    """A CSV cell as a clean string; blank/NaN become "" rather than the text "nan".

    pandas represents an empty cell as NaN, which is TRUTHY, so ``value or ""``
    yields "nan" and sails through every emptiness check downstream.
    """
    if value is None:
        return ""
    s = str(value).strip()
    return "" if s.lower() in ("nan", "nat", "none") else s


# --- Mapping audit trail -----------------------------------------------------

@app.get("/mappings/audit")
def get_mapping_audit(request: Request, activity_id: Optional[int] = None,
                      limit: Optional[int] = None, offset: Optional[int] = None,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """The append-only journal of factor-binding decisions, oldest first.

    PAGINATED (default 100 events); `summary` counts the WHOLE journal, not the page, so
    a reader cannot mistake one window for the complete record.
    """
    from .services.mapping_audit import history_page, summary
    from .services.pagination import next_link_headers, page_block
    limit, offset = _page_args(limit, offset)
    if activity_id is not None:
        # Another tenant's activity is a 404, as on /mappings/audit/as_at — not an empty
        # journal, which reads as "this activity was never mapped".
        _get_own_activity(db, org, activity_id)
    page = history_page(db, org.id, activity_id, limit=limit, offset=offset)
    return JSONResponse({"summary": summary(db, org.id),
                         "page": page_block(page, limit, offset),
                         "events": page["rows"]},
                        headers=next_link_headers(request, page))


@app.get("/mappings/audit/as_at")
def get_binding_as_at(activity_id: int, at: str,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """What an activity was bound to at a moment in time.

    The question an assuror actually asks, and the one an in-place status column
    cannot answer.
    """
    from .models import ActivityRecord as _AR
    from .services.mapping_audit import binding_as_at
    owned = db.query(_AR).filter(_AR.id == activity_id,
                                 _AR.organisation_id == org.id).first()
    if owned is None:
        raise HTTPException(status_code=404,
                            detail="activity not found for this organisation")
    return JSONResponse(binding_as_at(db, activity_id, at))


# --- Versioned classification crosswalks -------------------------------------

@app.post("/crosswalks")
def register_crosswalk(from_scheme: str = Query(...), to_scheme: str = Query(...),
                       source: str = Query(...), table_version: str = Query(...),
                       licence: Optional[str] = None, url: Optional[str] = None,
                       _: None = Depends(require_admin),
                       db: Session = Depends(get_db)):
    """Register a versioned concordance table between two classification schemes.

    ADMIN-GATED. A concordance is published reference data (Eurostat, UN) shared by
    every tenant, and `resolve` picks the newest registration when no version is
    pinned — so a tenant able to register one could silently redirect another
    tenant's unversioned lookups to a table of their own. Same gate as FX, CPI,
    residual mix and the CBAM tables, for the same reason.

    A tenant's OWN crosswalk (chart-of-accounts -> UNSPSC) is a different object: the
    tenant registers it with POST /crosswalks/own, it is visible to that organisation
    only, and it never answers another organisation's lookup. This endpoint registers
    platform tables only.
    """
    from .services.crosswalk import register
    out = register(db, from_scheme=from_scheme, to_scheme=to_scheme, source=source,
                   table_version=table_version, licence=licence, url=url)
    if not out["registered"] and not out.get("idempotent"):
        raise HTTPException(status_code=400, detail=out["reason"])
    return JSONResponse(out)


@app.post("/crosswalks/{crosswalk_id}/mappings")
def add_crosswalk_mappings(crosswalk_id: int,
                           _: None = Depends(require_admin),
                           db: Session = Depends(get_db),
                           raw: bytes = Depends(_request_body)):
    """Add concordance rows. Body is a JSON array of
    {from_code, to_code, partial?, note?}.

    ADMIN-GATED. This handler resolved the caller's organisation and then never used
    it: any tenant key could add rows to any tenant's table. Adding candidates widens
    the measured dispersion of every hop through it, so one POST moved another
    tenant's next published uncertainty band by a factor of six.

    Platform tables only: a tenant's own table is 404 here. The batch is all or
    nothing — one malformed row is a 400 naming every bad row, and nothing is added —
    and a row already in the table is reported under `already_present`, not a 500.
    """
    from .services.crosswalk import add_mappings
    from .services.crosswalk_tenant import CrosswalkRefused
    try:
        out = add_mappings(db, crosswalk_id, _json_body(raw))
    except CrosswalkRefused as exc:
        _refuse(exc.status, exc.message, **exc.context)
    if out.get("reason"):
        raise HTTPException(status_code=404, detail=out["reason"])
    return JSONResponse(out)


def _json_body(raw: bytes):
    """The parsed JSON body, or a 400."""
    try:
        return _json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be a JSON array")


@app.post("/crosswalks/own", openapi_extra=_documented_body(CrosswalkRegistrationBody))
def register_own_crosswalk(request: Request,
                           from_scheme: Optional[str] = Query(None),
                           to_scheme: Optional[str] = Query(None),
                           table_version: Optional[str] = Query(None),
                           principal: "Principal" = Depends(current_principal),
                           db: Session = Depends(get_db),
                           raw: bytes = Depends(_request_body)):
    """Register a version of this organisation's OWN chart of accounts mapped to another
    scheme (GL 6100 -> UNSPSC 44121600): the first hop of a spend line's chain.

    A preparer judgement, not reference data. `from_scheme` must be CHART_OF_ACCOUNTS;
    any other pair is 400 (platform concordances: POST /crosswalks, operator only). The
    table is visible to this organisation only and records who registered it. Once the
    organisation has a table for a pair, a CHART_OF_ACCOUNTS hop for that pair resolves
    against its own tables only, and a pinned version it lacks is unresolved rather than
    answered by a platform table. Re-registering a version it has is idempotent.
    Same write gate as every POST: a read-only token or an auditor is 403.

    The schemes and `table_version` are codes and stay in the query. `source` (who
    prepared the mapping, REQUIRED), `licence` and `url` travel in the JSON body: the
    access log keeps URLs verbatim, so any of them in the query string is refused. The
    body is read after the credential is checked (`_narrative_body`).
    """
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    from .services.crosswalk_tenant import CrosswalkRefused, register_own
    _reject_narrative_query_params(request, "source", "licence", "url")
    body = _require_body(_narrative_body(request, raw, CrosswalkRegistrationBody),
                         "source", "licence (optional)", "url (optional)")
    actor, actor_user_id = actor_fields(principal)
    try:
        return JSONResponse(register_own(
            db, principal.org.id, from_scheme=from_scheme, to_scheme=to_scheme,
            source=body.source, table_version=table_version, licence=body.licence,
            url=body.url, actor=actor, actor_user_id=actor_user_id, now=_utcnow_iso()))
    except CrosswalkRefused as exc:
        _refuse(exc.status, exc.message, **exc.context)


@app.post("/crosswalks/own/{crosswalk_id}/mappings")
def add_own_crosswalk_mappings(crosswalk_id: int,
                               principal: "Principal" = Depends(current_principal),
                               db: Session = Depends(get_db),
                               raw: bytes = Depends(_request_body)):
    """Add rows to one of this organisation's own tables. Body is a JSON array of
    {from_code, to_code, partial?, note?}, at most 5,000 rows.

    All or nothing: one malformed row is a 400 naming every bad row, and nothing is
    added. A row already in the table (same from_code and to_code) is reported under
    `already_present` and left as stored: rows are add-only, so a changed mapping is a
    new table version. Each row records who added it and when. Another organisation's
    table, or a platform table, is 404.
    """
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    from .services.crosswalk_tenant import CrosswalkRefused, add_own_mappings
    actor, actor_user_id = actor_fields(principal)
    try:
        return JSONResponse(add_own_mappings(
            db, principal.org.id, crosswalk_id, _json_body(raw), actor=actor,
            actor_user_id=actor_user_id, now=_utcnow_iso()))
    except CrosswalkRefused as exc:
        _refuse(exc.status, exc.message, **exc.context)


@app.post("/crosswalks/own/{crosswalk_id}/retire",
          openapi_extra=_documented_body(CrosswalkRetirementBody))
def retire_own_crosswalk(crosswalk_id: int, request: Request,
                         principal: "Principal" = Depends(current_principal),
                         db: Session = Depends(get_db),
                         raw: bytes = Depends(_request_body)):
    """Withdraw one of this organisation's own tables from resolution. JSON body: a
    REQUIRED non-blank `reason`, recorded with who retired it and when. It is narrative,
    so a `reason` in the query string is refused rather than read (the access log keeps
    URLs verbatim).

    An unpinned hop then resolves against the newest LIVE version for the pair; a hop
    pinned to this version is unresolved, naming the retirement; if every version is
    retired, such hops are unresolved, never answered by a platform table. The response
    names which version unpinned hops resolve against now. The table keeps its id and
    rows, because frozen lines name it, so no frozen run changes; it takes no more rows
    and is not reinstated (register a new version). Retiring it again changes nothing.
    Another organisation's table, or a platform table, is 404. Same write gate as every
    POST, checked before the body is read (`_narrative_body`).
    """
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    from .services.crosswalk_tenant import CrosswalkRefused, retire_own
    _reject_narrative_query_params(request, "reason")
    body = _narrative_body(request, raw, CrosswalkRetirementBody)
    actor, actor_user_id = actor_fields(principal)
    try:
        return JSONResponse(retire_own(db, principal.org.id, crosswalk_id,
                                       reason=body.reason if body is not None else None,
                                       actor=actor, actor_user_id=actor_user_id,
                                       now=_utcnow_iso()))
    except CrosswalkRefused as exc:
        _refuse(exc.status, exc.message, **exc.context)


@app.get("/crosswalks/own/{crosswalk_id}")
def read_own_crosswalk(crosswalk_id: int, limit: Optional[int] = None,
                       offset: Optional[int] = None,
                       org: Organisation = Depends(current_org),
                       db: Session = Depends(get_db)):
    """One of this organisation's own tables with a page of its rows, each naming who
    added it. Another organisation's table, or a platform table, is 404. The list of
    this organisation's tables is GET /crosswalks/own."""
    from .services.crosswalk_tenant import CrosswalkRefused, own_table
    limit, offset = _page_args(limit, offset)
    try:
        return JSONResponse(own_table(db, org.id, crosswalk_id, limit, offset))
    except CrosswalkRefused as exc:
        _refuse(exc.status, exc.message, **exc.context)


@app.post("/activities/crosswalk_chain")
def declare_crosswalk_chain(activity_ids: Optional[str] = None,
                            category: Optional[str] = None,
                            source_file: Optional[str] = None,
                            principal: "Principal" = Depends(current_principal),
                            db: Session = Depends(get_db),
                            raw: bytes = Depends(_request_body)):
    """Declare the classification chain a set of activities was mapped through.

    Body is a JSON array of hops: {from_scheme, from_code, to_scheme,
    table_version?}. PREPARER-DECLARED and never written by the engine — an
    inferred chain would be indistinguishable from one the preparer stood behind.
    A CHART_OF_ACCOUNTS hop resolves against this organisation's own table
    (POST /crosswalks/own) when it has one for the pair, and each frozen hop names the
    table that answered it.
    Being a judgement, it records the authenticated principal that declared it
    (`crosswalk_chain_actor`, services/attribution.py).

    Once declared, the chain's measured variance is frozen onto each line at the
    next calculation and widens that line's Monte Carlo band when the propagation
    is asked to include it.

    Explicit `activity_ids` are ALL OR NOTHING (`_named_activity_ids`): one that is not
    this organisation's activity is 404, and nothing is updated. So is the chain: a hop
    whose from_scheme, from_code or to_scheme is not a non-empty string, or whose
    table_version or factor_source is not a string, is 400 naming the hop's index and
    the key (`error.context.bad_hops`), and nothing is declared. So is a table_version
    that is blank (leave it out, or null, for an unpinned hop), hop text the database
    cannot store (NUL, half a surrogate pair), and a key a hop lacks (`tableVersion`).
    """
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _utcnow_iso
    from .services.crosswalk import chain_uncertainty
    from .services.crosswalk_chain import MalformedChain, check_chain
    org = principal.org
    try:
        hops = _json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be a JSON array of hops")
    if not isinstance(hops, list) or not hops:
        raise HTTPException(status_code=400,
                            detail="body must be a non-empty JSON array of hops")
    try:
        hops = check_chain(hops, refuse_unknown_keys=True)
    except MalformedChain as exc:
        _refuse_malformed_chain(exc, "nothing was declared")
    if not (activity_ids or category or source_file):
        raise HTTPException(
            status_code=400,
            detail="supply activity_ids, category or source_file — declaring one "
                   "chain across an entire organisation would defeat the purpose")

    q = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id, _live())
    ids = _named_activity_ids(db, org.id, activity_ids)
    if ids is not None:
        q = q.filter(ActivityRecord.id.in_(ids))
    if category:
        q = q.filter(_of_category(category))
    if source_file:
        q = q.filter(ActivityRecord.source_file == source_file)

    rows = q.all()
    _refuse_ids_excluded(ids, rows)
    # Show the caller what they are committing to, resolved now: built BEFORE the commit,
    # so a preview that cannot be built leaves nothing declared.
    preview = chain_uncertainty(db, hops, org.id)
    who, now = actor_fields(principal), _utcnow_iso()
    for a in rows:
        a.crosswalk_chain = _json.dumps(hops)
        stamp_declaration(a, "crosswalk_chain", who, now)
    declared = [a.id for a in rows]     # before the commit, after which each is read again
    db.commit()
    return JSONResponse({
        "activities_updated": len(rows),
        "activity_ids": declared,
        "declared_by": who[0],
        "chain": preview,
        "note": "The chain is frozen onto each line at the NEXT calculation, so a "
                "later concordance revision cannot move an already-filed interval.",
    })


@app.get("/crosswalks/resolve")
def resolve_crosswalk(from_scheme: str, from_code: str, to_scheme: str,
                      table_version: Optional[str] = None,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """Resolve one code to its candidate set, with the measured uncertainty.

    Uncertainty is the dispersion of the candidate set's own factor values, not a
    pedigree score: a one-to-one hop is exactly zero, which no fixed 1-5 score can
    express.

    A CHART_OF_ACCOUNTS hop resolves against this organisation's own table when it has
    one for the pair (POST /crosswalks/own), and then only against its own; every other
    hop against platform tables. `table_owner`, `table_id` and `table_version` say which
    table answered. The hop is checked as a declared chain's are: a blank pin, or
    text the database cannot store, is 400 naming the key.
    """
    from .services.crosswalk import hop_uncertainty
    from .services.crosswalk_chain import MalformedChain, check_chain
    hop = {"from_scheme": from_scheme, "from_code": from_code, "to_scheme": to_scheme,
           "table_version": table_version}
    try:
        (hop,) = check_chain([hop])
    except MalformedChain as exc:
        _refuse_malformed_chain(exc, "nothing was resolved")
    return JSONResponse(hop_uncertainty(
        db, from_scheme=from_scheme, from_code=from_code, to_scheme=to_scheme,
        table_version=hop["table_version"], org_id=org.id))


@app.post("/crosswalks/chain")
def resolve_crosswalk_chain(org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db),
                            raw: bytes = Depends(_request_body)):
    """Combine a chain of hops. Body is a JSON array of
    {from_scheme, from_code, to_scheme, table_version?}. A malformed hop is 400 naming
    its index and key, as at declaration."""
    from .services.crosswalk import chain_uncertainty
    from .services.crosswalk_chain import MalformedChain
    try:
        hops = _json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be a JSON array")
    if not isinstance(hops, list) or not hops:
        raise HTTPException(status_code=400,
                            detail="body must be a non-empty JSON array of hops")
    try:
        return JSONResponse(chain_uncertainty(db, hops, org.id, refuse_unknown_keys=True))
    except MalformedChain as exc:
        _refuse_malformed_chain(exc, "nothing was resolved")


def _refuse_malformed_chain(exc, outcome: str):
    """400 for a chain with a hop the resolver cannot read, naming every problem."""
    _refuse(400, f"{exc}; {outcome}", bad_hops=exc.problems[:100],
            bad_hop_count=len(exc.problems))


# --- PACT v3 HOST side: serving the network ----------------------------------
# NOTE ON ROUTING: the token endpoint is deliberately NOT under /3. Everything
# else is /3/..., but the spec puts the token at {auth-base}/auth/token and the
# conformance runner defaults auth-base to base — routing it under /3 fails the
# first test case and aborts the whole run.

@app.post("/pact/clients")
def create_pact_client(request: Request,
                       body: Optional[PactClientBody] = None,
                       principal: Principal = Depends(require_tenant_admin),
                       db: Session = Depends(get_db)):
    """Mint client credentials for one data recipient.

    Separate from the tenant X-API-Key: a partner must be revocable without
    touching the owner's own access.

    TENANT ADMIN, NOT MERELY WRITE. The response carries a client secret that exchanges
    at `/auth/token` for a bearer reading every footprint this tenant publishes. Gated on
    `current_org`, a member's write token could mint one and hand the tenant's published
    data to a party nobody with authority over access had approved.
    """
    from .services.pact_host import create_client
    _reject_narrative_query_params(request, "partner_name")
    return JSONResponse(create_client(
        db, principal.org.id, body.partner_name if body else None))


@app.post("/pact/clients/{client_id}/revoke")
def revoke_pact_client(client_id: str,
                       principal: Principal = Depends(require_tenant_admin),
                       db: Session = Depends(get_db)):
    """Revoke one partner's client credentials and invalidate its live tokens.

    The promise that a partner is revocable without touching the owner's own access had
    no route behind it, and `PactClient.revoked` was written by nothing. Scoped to the
    calling organisation: one tenant cannot revoke another's partner.

    TENANT ADMIN, the same gate as `POST /tokens/{id}/revoke`: cutting off a partner is
    deciding who may read this tenant's data, not editing inventory.
    """
    from .services.pact_host import revoke_client
    out = revoke_client(db, principal.org.id, client_id)
    if not out["revoked"]:
        raise HTTPException(status_code=404, detail=out["reason"])
    return JSONResponse(out)


@app.post("/auth/token")
def pact_token(request: Request, db: Session = Depends(get_db),
               form: dict = Depends(_request_form)):
    """OAuth2 client-credentials grant (PACT v3 section 5.5.1).

    Credentials arrive as HTTP Basic. The prose implies form fields named
    client_id/client_secret, but the spec's own example and the conformance runner
    send Authorization: Basic base64(id:secret) with only grant_type in the body —
    a host reading the body alone fails immediately. Both are accepted.
    """
    from .services.pact_host import issue_token, parse_basic_auth
    if (form.get("grant_type") or "").strip() not in ("client_credentials", ""):
        return JSONResponse({"error": "unsupported_grant_type",
                             "error_description": "only client_credentials is supported"},
                            status_code=400)
    creds = parse_basic_auth(request.headers.get("authorization"))
    if creds is None:
        cid, secret = form.get("client_id"), form.get("client_secret")
        if not cid or not secret:
            return JSONResponse(
                {"error": "invalid_client",
                 "error_description": "supply credentials via HTTP Basic, or as "
                                      "client_id/client_secret in the body"},
                status_code=401)
        creds = (cid, secret)
    out = issue_token(db, creds[0], creds[1])
    if not out["ok"]:
        return JSONResponse({"error": out["error"],
                             "error_description": out["error_description"]},
                            status_code=401)
    return JSONResponse({"access_token": out["access_token"],
                         "token_type": out["token_type"],
                         "expires_in": out["expires_in"]})


@app.get("/.well-known/openid-configuration")
def pact_openid_configuration(request: Request):
    """Discovery. SHOULD, not MUST — the two conformance cases for it are the only
    non-mandatory ones."""
    base = str(request.base_url).rstrip("/")
    return JSONResponse({"issuer": base, "token_endpoint": f"{base}/auth/token",
                         "grant_types_supported": ["client_credentials"],
                         "token_endpoint_auth_methods_supported": ["client_secret_basic"]})


@app.get("/3/footprints", description=LIST_FOOTPRINTS_CONTRACT)
def pact_list_footprints(request: Request, limit: int = 100, offset: int = 0,
                         db: Session = Depends(get_db)):
    """ListFootprints (section 5.6.3); partners read LIST_FOOTPRINTS_CONTRACT."""
    from .services.pact_host import (
        error, link_header, list_footprints, resolve_token, served_document,
    )
    from .services.pact_validity import query_date_filters
    auth = resolve_token(db, request.headers.get("authorization"))
    if not auth["ok"]:
        return JSONResponse(error(auth["code"], auth["message"]), status_code=401)
    if limit < 1 or limit > 1000:
        return JSONResponse(error("BadRequest", "limit must be 1..1000"),
                            status_code=400)
    if offset < 0:
        return JSONResponse(error("BadRequest", "offset must be >= 0"),
                            status_code=400)

    q = request.query_params
    # Every `status` given, each checked: q.get kept only the LAST of a repeated key and
    # dropped the rest unchecked, the narrowing RequestCreatedEvent's status list had.
    statuses = [s for s in q.getlist("status") if s]
    if any(s.strip().lower() not in ("active", "deprecated") for s in statuses):
        return JSONResponse(error("BadRequest",
                                  "status must be Active or Deprecated"),
                            status_code=400)
    # The v2 OData $filter is deprecated in v3 and must not be honoured.
    if any(k.startswith("$") for k in q.keys()):
        return JSONResponse(error("BadRequest",
                                  "the OData $filter syntax was deprecated in v3; use "
                                  "the discrete query parameters"),
                            status_code=400)
    try:
        dates = query_date_filters(q)
    except ValueError as exc:
        return JSONResponse(error("BadRequest", str(exc)), status_code=400)

    page = list_footprints(
        db, auth["organisation_id"], limit=limit, offset=offset,
        product_ids=q.getlist("productId"), company_ids=q.getlist("companyId"),
        geographies=q.getlist("geography"),
        classifications=q.getlist("classification"),
        status=statuses or None, **dates)

    headers = {}
    if page["has_more"]:
        keep = {k: q.getlist(k) for k in q.keys() if k not in ("offset",)}
        base = str(request.base_url).rstrip("/")
        headers["Link"] = link_header(base, "/3/footprints", keep,
                                      page["next_offset"])
    return _pact_hand_over(
        request, db, auth, page["rows"], via="list",
        render=lambda: _ExactJSON(
            {"data": [served_document(r) for r in page["rows"]]}, headers=headers))


def _pact_hand_over(request: Request, db: Session, auth: dict, rows: list, *, via: str,
                    render):
    """Hand footprints to a PACT partner: RENDER, then record the hand-over and commit,
    then return the rendered bytes — so nothing is recorded that was not served, and
    nothing is served that was not recorded (services/pact_holdings.py). Either failure
    refuses the read with a PACT error (section 4.13.1) and serves nothing. `render` uses
    Starlette's own JSONResponse (`_ExactJSON`): a partner's document is served exactly as
    stored or not at all, never with a figure nulled as the app's own JSONResponse does."""
    from sqlalchemy.exc import SQLAlchemyError
    from .services import pact_holdings
    from .services.pact_host import error
    try:
        response = render()
    except (ValueError, TypeError):
        return JSONResponse(error("InternalError", "a stored footprint could not be "
                                  "rendered as JSON; nothing was served"), status_code=500)
    try:
        pact_holdings.hand_over(
            db, organisation_id=auth["organisation_id"],
            pact_client_id=auth["pact_client_id"], pf_ids=[r.pf_id for r in rows],
            via=via, source=f"//{request.url.netloc}/3/events")
    except SQLAlchemyError:
        db.rollback()
        return JSONResponse(error("InternalError", "the hand-over could not be recorded, "
                                  "so nothing was served; retry"), status_code=500)
    return response


@app.get("/3/footprints/{footprint_id}")
def pact_get_footprint(footprint_id: str, request: Request,
                       db: Session = Depends(get_db)):
    """GetFootprint by PACT id, compared case-insensitively (RFC 4122). Served with its
    real status (section 7.2.1), and recorded as held by this partner before it is
    returned (services/pact_holdings.py)."""
    from sqlalchemy import func
    from .models import ProductFootprint
    from .services.pact_host import error, resolve_token, served_document
    auth = resolve_token(db, request.headers.get("authorization"))
    if not auth["ok"]:
        return JSONResponse(error(auth["code"], auth["message"]), status_code=401)
    row = db.query(ProductFootprint).filter(
        ProductFootprint.organisation_id == auth["organisation_id"],
        ProductFootprint.direction == "published",
        func.lower(ProductFootprint.pf_id) == footprint_id.strip().lower()).order_by(
        ProductFootprint.id).first()
    if row is None:
        return JSONResponse(error("NotFound", f"no footprint with id {footprint_id}"),
                            status_code=404)
    return _pact_hand_over(request, db, auth, [row], via="get",
                           render=lambda: _ExactJSON({"data": served_document(row)}))


@app.post("/3/events")
def pact_events(request: Request, db: Session = Depends(get_db),
                raw: bytes = Depends(_request_body)):
    """Events endpoint, CloudEvents structured content mode (PACT v3 section 5.8).

    WHAT A PARTNER CAN RELY ON — this description is what a partner integrates against.

    * Authentication is the PACT bearer token from `/auth/token`. Anything invalid —
      credentials, media type, JSON, envelope, event data — is a 4xx with the spec's
      Error object `{code, message}`.
    * A `RequestCreatedEvent`'s filters are checked as section 5.8.1 types them before
      anything is queued: `productId`, `companyId`, `geography` and `classification` are
      arrays of strings; `validOn`, `validAfter` and `validBefore` date-times with their
      zone (`2027-01-01T00:00:00Z`), matched as `GET /3/footprints` matches them; `status`
      the string `Active` or `Deprecated`, in any case — a non-empty array of those is
      accepted too, and matches either. A filter that is absent or null filters nothing.
      Any other value, `""` too, or a filter named twice, is `400` `BadRequest` naming the
      field; nothing is queued.
    * An ACCEPTED event is answered `200` with an EMPTY body, for every event type. No
      body is returned at all; a client that read the former `callback` description will
      find nothing, and must wait for the event instead.
    * A `RequestCreatedEvent` that is accepted gets EXACTLY ONE answer: a
      `RequestFulfilledEvent` carrying every matching footprint, or — when nothing
      matches, since a fulfilled event with zero footprints is non-conformant — a
      `RequestRejectedEvent` with error code `NotFound`. Its `data.requestEventId` echoes
      your event's `id` byte-for-byte. The answer is decided and queued in the same
      transaction before the 200 is sent, so a 200 always means an answer is queued or
      was already delivered. Resending the same request (same `id`, same client) is
      acknowledged again with 200 and is NOT answered a second time — except that if
      delivery of its answer had been given up on, the resend re-arms delivery of that
      same answer (same CloudEvents `id`, same bytes). A resend is checked first, like
      any event: one that fails a check is answered `400` and re-arms nothing, even when
      the request it repeats was accepted before that check existed (a validity bound
      given as a date with no time, say). Resent under the same `id` with the field
      corrected, it re-arms that same answer.
    * The answer is POSTed ASYNCHRONOUSLY, by a separate delivery worker, to the events
      URL the data owner configured for YOUR client (`PUT /pact/clients/{id}/recipient`)
      — never to the event's `source` or any other address taken from the event. The
      worker first obtains a token from the token URL configured alongside it, using
      the client id and secret you issued to the data owner (OAuth2 client credentials,
      HTTP Basic). If no events URL is configured for your client, the request is refused
      with `400` and nothing is queued, because there would be nowhere to answer.
    * A request matching more than 1000 footprints is refused with `400` and nothing is
      queued; narrow it. A partial answer would be indistinguishable from a complete one.
    * Delivery is AT LEAST ONCE: a redelivery carries the same CloudEvents `id` and the
      same bytes, so discard duplicates by `id`. Failures are retried on a fixed schedule
      (1 min, 5 min, 30 min, 2 h, 6 h, 12 h, 24 h — eight attempts, the last about 44.6
      hours after the first) when your endpoint answers 408, 429 or 5xx or cannot be
      reached; a 401 is answered with one resend under a freshly issued token; any other
      4xx from your events endpoint ends delivery. Your TOKEN endpoint refusing the token
      request (any 4xx but 408 and 429) does not: the token is not per event — it is
      asked for before the event is sent, or anew after a 401 — so it is filed as a
      configuration for the data owner to correct. A
      redirect (3xx) is NOT followed: it too is filed as a configuration for the data
      owner to correct — the data owner sees only the scheme and host of your
      `Location`, never its path or query. Once the data owner has re-saved your
      endpoint, an answer held this way is sent when the data owner requeues it or you
      resend the request, and a notice when you are next handed a footprint it concerns.
      An answer not delivered within 72 hours of acceptance is abandoned (section 5.8),
      not sent late.
    * If the data owner revokes its own access (`POST /organisations/revoke_key`), answers
      already queued for you are HELD, not sent, until that is lifted — and abandoned if
      it is not lifted within the same 72 hours.
    * The token request uses HTTP Basic with the client id and secret each
      form-urlencoded first (RFC 6749 section 2.3.1).
    * Every OTHER valid event type — `PublishedEvent`, and a `RequestFulfilledEvent` or
      `RequestRejectedEvent` sent to us — is validated and acknowledged with 200 and an
      empty body, and nothing further is done with it: no footprint is fetched or
      imported as a result.
    * A superseded footprint is served with `status` `Deprecated` (section 7.2.1) — by
      `GET /3/footprints`, `GET /3/footprints/{id}` and in a `RequestFulfilledEvent` —
      and is otherwise the document as published.
    * This host QUEUES a `PublishedEvent` (section 5.8.4) for you when a footprint you
      were handed by any of those three is superseded, or was already superseded when it
      was handed to you. Each one names ONE footprint in `data.pfIds`: the footprint
      that was CURRENT when the notice was queued, reached through every supersession
      known then. A queued notice is not rewritten: if the footprint it names is itself
      superseded before delivery, the notice still names it — GetFootprint then serves it
      `Deprecated` — and the newer footprint is queued to you in a notice of its own. You
      are not told of one you were already handed. A chain that supersedes itself in a
      cycle has no current footprint, so nothing is queued for it; its footprints are
      served `Deprecated`. It is delivered exactly as an answer is — same retry schedule,
      at least once, abandoned after 72 hours — to the events endpoint the data owner
      configured for you. If none is configured it is NOT delivered: it stays in the data
      owner's outbox as `undeliverable` until one is configured and it is requeued. A
      notice abandoned after its retries is revived — queued again — the next time you
      are handed a footprint it concerns; one that was `undeliverable` — no endpoint,
      rejected credentials, a token endpoint that refused the token request or issued no
      usable bearer token, a redirect — is revived that way only once the data owner has
      re-saved your endpoint since the attempt that failed. A notice your events endpoint
      refused — delivery ended by a 4xx, as above — is NOT sent again because you read
      the footprint again: the same event would be refused again.
      It stays in the data owner's outbox until the data owner requeues it. A newer
      footprint is a notice of its own. Nothing is queued for a footprint you were never
      handed, nor once your credentials are revoked.
    * Recording what you were handed is part of a read: if it cannot be recorded, the
      read is refused with `500` and PACT error code `InternalError`, and nothing is
      served; retry. Likewise a `RequestCreatedEvent` whose answer was queued but whose
      check for superseded footprints failed is answered `500` `InternalError`; resend the
      same event (it is not answered twice).

    Not yet verified against the official conformance tool.
    """
    from .services.pact_host import (EVENT_TYPES, error, event_object,
                                     is_cloudevents_media_type, resolve_token, validate_event)
    from .services.pact_outbound import accept_request_created
    auth = resolve_token(db, request.headers.get("authorization"))
    if not auth["ok"]:
        return JSONResponse(error(auth["code"], auth["message"]), status_code=401)
    if not is_cloudevents_media_type(request.headers.get("content-type")):
        return JSONResponse(
            error("BadRequest",
                  "events must be sent in CloudEvents structured content mode with "
                  "media type application/cloudevents+json"),
            status_code=400)
    try:
        body = _json.loads(raw, object_pairs_hook=event_object)
    except ValueError:
        return JSONResponse(error("BadRequest", "event body is not valid JSON"),
                            status_code=400)

    verdict = validate_event(body)
    if not verdict["valid"]:
        return JSONResponse(error(verdict["code"], verdict["message"]),
                            status_code=400)

    if verdict["event_type"] == EVENT_TYPES["request_created"]:
        out = accept_request_created(
            db, organisation_id=auth["organisation_id"], client_id=auth["client_id"],
            event=body, source=f"//{request.url.netloc}/3/events")
        if not out["accepted"]:
            return JSONResponse(error(out["code"], out["message"]),
                                status_code={"AccessDenied": 403,
                                             "InternalError": 500}.get(out["code"], 400))
    # 200 with an EMPTY body: the spec's "SHOULD return an empty response body". The
    # answer to a request, if any, is already committed to the outbox.
    return Response(status_code=200)


# --- PACT v3 outbound: recipient endpoints and the delivery outbox -----------------
# TENANT ADMINISTRATION, every one: configuring where a partner's events go — and with
# which of its credentials — decides where this tenant's footprints are sent, and the
# outbox names every partner and why delivery to it failed. A member's write token is a
# credential for inventory, not for this (#115).

@app.put("/pact/clients/{client_id}/recipient")
def put_pact_recipient(client_id: str, body: PactRecipientBody,
                       principal: Principal = Depends(require_tenant_admin),
                       db: Session = Depends(get_db)):
    """Configure where, and as whom, PACT events are delivered to this partner.

    `client_id` in the path is the credential this tenant issued to the partner
    (`POST /pact/clients`). In the body: `events_url` is the partner's `{base}/3/events`;
    `token_url` its OAuth2 token endpoint (PACT puts it at `{auth-base}/auth/token`);
    `recipient_client_id` and `recipient_client_secret` are the credentials THE PARTNER
    issued to this tenant. Both URLs must be https with no credentials, query or
    fragment, and a host that is an IP literal or a valid DNS name (labels of 1-63
    letters, digits, hyphens or underscores, 253 characters at most; an internationalised
    name in its xn-- form): one no resolver could ever be asked for is refused with 400
    here, not retried for two days. They are resolved and vetted again at every delivery.

    The secret is stored ENCRYPTED with the key in `PACT_OUTBOUND_SECRET_KEY`. Without a
    usable key this answers 503 and stores nothing. The secret is never returned — not
    here, not by GET, not in the export, not in an error. Every field is replaced on each
    call, the secret included. Requires an owner or admin credential.
    """
    from .services.pact_outbound import configure_recipient
    out = configure_recipient(
        db, principal.org.id, client_id, events_url=body.events_url,
        token_url=body.token_url, recipient_client_id=body.recipient_client_id,
        client_secret=body.recipient_client_secret.get_secret_value())
    if not out["ok"]:
        raise HTTPException(status_code=out["status"], detail=out["reason"])
    return JSONResponse(out["recipient"])


@app.get("/pact/clients/{client_id}/recipient")
def get_pact_recipient(client_id: str,
                       principal: Principal = Depends(require_tenant_admin),
                       db: Session = Depends(get_db)):
    """The delivery configuration for one partner, without its secret. Admin only."""
    from .services.pact_outbound import get_recipient
    out = get_recipient(db, principal.org.id, client_id)
    if not out["ok"]:
        raise HTTPException(status_code=out["status"], detail=out["reason"])
    return JSONResponse(out["recipient"])


@app.get("/pact/outbox")
def list_pact_outbox(status: Optional[str] = None,
                     limit: Optional[int] = None, offset: Optional[int] = None,
                     principal: Principal = Depends(require_tenant_admin),
                     db: Session = Depends(get_db)):
    """The outbound PACT events and every attempt to deliver each, newest first.

    `status=dead_letter` returns the dead-letter queue: `failed` (the recipient's events
    endpoint refused the event, or its credentials were revoked), `dead` (retries
    exhausted, or — `abandoned: true` — not delivered within 72 hours of acceptance) and
    `undeliverable` (blocked on configuration — no endpoint, no usable key, a secret that
    will not decrypt, a refused destination, credentials the recipient rejects
    (`credentials_rejected`: its token endpoint answered 400 or 401), a token endpoint
    that refuses the token request with any other 4xx but 408 and 429
    (`token_endpoint_refused`: almost always a `token_url` that names nothing; a 403, a
    partner that does not allow this client or where it calls from), a
    redirect, which is never followed: `last_error` names the scheme and host it pointed
    to, never its path or query; a token endpoint that answers 2xx without a usable
    bearer token: `last_error` gives its status, media type, length and what was
    missing, never its body — almost always a `token_url` that names a web page, or a
    token no Authorization header can carry, which the partner must stop issuing; once
    it has, re-save the endpoint and requeue the row (`POST /pact/outbox/{id}/requeue`);
    a notice is also revived by the partner's next read after the re-save). Each row's
    `endpoint_version` is the recipient endpoint's `config_version` (bumped by every PUT)
    that its last attempt used, 0 if none was configured: an undeliverable notice is
    revived by a read only once they differ. A row a redirect closed
    while a 3xx was still classed a refusal stays `failed`, with `last_error_class`
    `redirect_not_followed`, as does one closed by such a token answer while that was
    (`token_response_invalid`), and one a token endpoint's 4xx other than 400 and 401
    closed while that was (`http_status`, its last attempt at stage `token`): fix the
    endpoint and requeue it. A `pending` event with
    `held: true` is not being sent because this organisation's access was revoked;
    `last_error` says so, and it goes once the revocation is lifted (or is abandoned at
    72 hours). `counts` and `dead_letter_count` cover the whole outbox whatever the
    filter, so a dead letter is visible from any page. Nothing in a dead-letter state is
    deleted; requeue one with `POST /pact/outbox/{id}/requeue`. Admin only.
    """
    from .services.pact_outbox import outbox_page
    limit, offset = _page_args(limit, offset)
    try:
        return JSONResponse(outbox_page(db, principal.org.id, status=status,
                                        limit=limit, offset=offset))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/pact/outbox/{outbound_id}/requeue")
def requeue_pact_outbound(outbound_id: int,
                          principal: Principal = Depends(require_tenant_admin),
                          db: Session = Depends(get_db)):
    """Put one dead letter back in the queue, due now, with a fresh retry budget and a
    fresh 72-hour window.

    For after the cause is fixed: an endpoint or credential corrected, the key set.
    409 for an event that is pending or delivered. Its attempt history is kept. Admin only.
    """
    from .services.pact_outbound import requeue
    out = requeue(db, principal.org.id, outbound_id)
    if not out["ok"]:
        raise HTTPException(status_code=out["status"], detail=out["reason"])
    return JSONResponse(out)


# --- SBTi Corporate Net-Zero Standard V2.0 -----------------------------------

@app.get("/reports/sbti_v2")
def get_sbti_v2_report(run_id: Optional[int] = None,
                       base_run_id: Optional[int] = None,
                       turnover_eur: Optional[float] = None,
                       fte: Optional[int] = None,
                       balance_sheet_eur: Optional[float] = None,
                       high_income_country: Optional[bool] = None,
                       target_id: Optional[int] = None,
                       scope3_target_categories: Optional[str] = None,
                       org: Organisation = Depends(current_org),
                       db: Session = Depends(get_db)):
    """SBTi V2.0 significance, company categorisation and target boundary.

    Significance is 5% of scope 3 categories 1-14 in the PHYSICAL inventory — never
    total Scope 3, never the whole inventory, and never including category 15. There
    is no aggregate coverage floor: the old 67% rule is gone and nothing backstops it.
    The C14.1 boundary is judged over `target_id` (a near-term target) or
    `scope3_target_categories` ("5,7" or "none"); with neither it is not determinable.
    """
    from .reports.sbti_v2 import sbti_v2_report
    from .services.sbti_v2 import check_company_inputs
    from .services.sbti_v2_boundary import scope3_target_boundary_input
    if run_id is not None:
        run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                              CalculationRun.organisation_id == org.id).first()
    else:
        run = db.query(CalculationRun).filter(CalculationRun.organisation_id == org.id)\
            .order_by(CalculationRun.id.desc()).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run not found for this organisation")
    base_run = None
    if base_run_id is not None:
        base_run = db.query(CalculationRun).filter(
            CalculationRun.id == base_run_id,
            CalculationRun.organisation_id == org.id).first()
        if base_run is None:
            raise HTTPException(status_code=404,
                                detail="base_run_id not found for this organisation")
    try:
        check_company_inputs(turnover_eur=turnover_eur, fte=fte,
                             balance_sheet_eur=balance_sheet_eur)
        covered, basis = scope3_target_boundary_input(
            db, org.id, target_id=target_id,
            scope3_target_categories=scope3_target_categories)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse(with_guidance(sbti_v2_report(
        db, run, turnover_eur=turnover_eur, fte=fte,
        balance_sheet_eur=balance_sheet_eur, high_income_country=high_income_country,
        base_run=base_run, covered_categories=covered, covered_basis=basis)))


@app.post("/sbti_v2/scope2_conformance")
def check_scope2_conformance(target_types: str = Query(...),
                             company_category: Optional[str] = None,
                             projected_electricity_growth: Optional[float] = None,
                             coverage_pct: Optional[float] = None,
                             org: Organisation = Depends(current_org)):
    """C12 Scope 2 target conformance. `target_types` is comma-separated.

    ONE target suffices — V2.0 does NOT require a location-based plus market-based
    pair. That appeared in the consultation drafts and was dropped. `coverage_pct` has
    no default: an unstated coverage is not 100%, and an input that decides the answer
    and was not given makes it `determinable: false`. Non-finite or out-of-range values
    are a 400.
    """
    from .services.sbti_v2 import scope2_target_conformance
    types = [t.strip() for t in target_types.split(",") if t.strip()]
    if company_category not in (None, "A", "B"):
        raise HTTPException(status_code=400,
                            detail="company_category must be 'A' or 'B' — V2.0 defines "
                                   "exactly two categories, there is no Category C")
    try:
        return JSONResponse(scope2_target_conformance(
            types, company_cat=company_category,
            projected_electricity_growth=projected_electricity_growth,
            coverage_pct=coverage_pct))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# --- Period-over-period screening over DECLARED series -----------------------

@app.post("/activities/series_key")
def declare_series_key(series_key: str = Query(...),
                       activity_ids: Optional[str] = None,
                       category: Optional[str] = None,
                       source_file: Optional[str] = None,
                       principal: "Principal" = Depends(current_principal),
                       db: Session = Depends(get_db)):
    """Declare which physical series a set of activities belongs to.

    PREPARER-DECLARED and never written by the engine, for the same reason `scope`
    and `ghgp_category` are not: a derived value written here would be
    indistinguishable from a declaration on the next run. Nothing else on the row
    identifies a meter or a site, so an inferred key would merge physically
    distinct sites and report their sum as one trend. Being a judgement, it records
    the authenticated principal that declared it (`series_key_actor`).

    Select by explicit ids, or in bulk by category and/or source_file — the same
    two selectors /activities/coverage_window and /activities/entity use. Explicit ids
    are ALL OR NOTHING (`_named_activity_ids`): one that is not this organisation's
    activity is 404, and nothing is updated.
    """
    from .services.attribution import actor_fields, stamp_declaration
    from .services.calc import _utcnow_iso
    org = principal.org
    if not series_key.strip():
        raise HTTPException(status_code=400, detail="series_key must not be empty")
    _refuse_too_long("series_key", series_key.strip())
    if not (activity_ids or category or source_file):
        raise HTTPException(
            status_code=400,
            detail="supply activity_ids, category or source_file — declaring a series "
                   "across an entire organisation would defeat the purpose of the key")
    q = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id, _live())
    ids = _named_activity_ids(db, org.id, activity_ids)
    if ids is not None:
        q = q.filter(ActivityRecord.id.in_(ids))
    if category:
        q = q.filter(_of_category(category))
    if source_file:
        q = q.filter(ActivityRecord.source_file == source_file)
    rows = q.all()
    _refuse_ids_excluded(ids, rows)
    who, now = actor_fields(principal), _utcnow_iso()
    for a in rows:
        a.series_key = series_key.strip()
        stamp_declaration(a, "series_key", who, now)
    declared = [a.id for a in rows]     # before the commit, after which each is read again
    db.commit()
    return {"series_key": series_key.strip(), "activities_updated": len(rows),
            "activity_ids": declared, "declared_by": who[0]}


@app.post("/bills/validate")
def validate_utility_bill(provenance_tier: str = "text_layer",
                          org: Organisation = Depends(current_org),
                          raw: bytes = Depends(_request_body)):
    """Validate a PARSED utility bill and return candidate activity rows.

    This is the validation half of bill extraction, and the half that is actually built:
    register arithmetic, MPAN mod-11, unit sanity (kVArh and kVA are not energy), gas
    volume-to-kWh with the calorific value, ESPI read quality, supersession of an
    estimate by a catch-up read, and whether the invoice reconciles to its own line
    items. THERE IS NO OCR HERE — you supply the parsed bill, from whatever read it.

    That distinction is the point of `provenance_tier`: a figure lifted from an embedded
    Factur-X attachment and one guessed by OCR must never be mistaken for each other
    downstream, so the tier travels on every row alongside the document hash.

    Rows are SUGGESTIONS. Nothing enters an inventory from here — the reconciliation
    verdict travels with them, and a bill that does not reconcile still returns its rows
    so a human can see what was wrong rather than being told only that it failed.
    """
    from .services.bill_extraction import (
        PROVENANCE_TIERS, document_hash, reconcile, to_activity_rows,
    )
    if provenance_tier not in PROVENANCE_TIERS:
        raise HTTPException(status_code=400,
                            detail=f"provenance_tier must be one of {list(PROVENANCE_TIERS)}")
    try:      # NaN, Infinity and 1e400 too: a check over one reconciled as not failed
        bill = _finite.loads(raw or b"{}")
    except ValueError as exc:
        raise HTTPException(status_code=400,
                            detail=f"body must be a JSON object of finite numbers: {exc}")
    if not isinstance(bill, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")

    doc_hash = document_hash(raw)
    out = to_activity_rows(bill, doc_hash=doc_hash, provenance_tier=provenance_tier)
    return {
        "organisation_id": org.id,
        "document_hash": doc_hash,
        "provenance_tier": provenance_tier,
        "reconciliation": reconcile(bill),
        **out,
        "note": "Candidate rows only — nothing has been written. Review them, then post "
                "the ones you accept through the normal activity upload.",
    }


@app.get("/reports/series_screen_history")
def get_series_screen_history(period_ids: str = Query(...),
                              org: Organisation = Depends(current_org),
                              db: Session = Depends(get_db)):
    """Screen an ORDERED run of periods and reclassify persistent deviations.

    `period_ids` is a comma-separated list in chronological order, oldest first: 400 where
    one does not begin and end before the next, since growth read backwards is a fall.

    compare() screens ONE pair and cannot see a persistent shift — with two periods
    there is no way to tell a step from a spike. classify_level_shifts needs an
    accumulated history, and nothing assembled one, so the ISAE 3410 A101 treatment the
    module documented was unreachable: a site being commissioned was filed as a data
    defect every period, forever.
    """
    from .services.number_text import plain_int
    from .services.request_boundary import INT4
    from .services.series_screen import compare, classify_level_shifts, not_oldest_first
    ids = [p.strip() for p in period_ids.split(",") if p.strip()]
    try:
        ids = [plain_int(p) for p in ids]
    except ValueError:
        raise HTTPException(status_code=400, detail="period_ids must be integers")
    if any(not INT4[0] <= p <= INT4[1] for p in ids):       # no id is, and SQLite binds none
        raise HTTPException(status_code=404, detail="no period of this organisation has an id "
                                                    "of that size")
    if len(ids) < 3:
        raise HTTPException(
            status_code=400,
            detail="at least three periods are required: a level shift is a deviation "
                   "persisting across consecutive comparisons, and two periods yield "
                   "only one comparison")
    payloads = []
    for baseline, current in zip(ids, ids[1:]):
        result = compare(db, org.id, current, baseline)
        if result.get("status") == "period_not_found":
            # As /reports/series_screen: a period that is not this tenant's is a 404, not
            # a comparison filed as unavailable inside a 200.
            raise HTTPException(status_code=404, detail=result["reason"])
        if result.get("status") in ("baseline_not_earlier", "same_period"):
            raise HTTPException(status_code=400, detail=not_oldest_first(
                db, org.id, ids, baseline, current))
        payloads.append(result)
    out = classify_level_shifts(payloads)
    return {"period_ids": ids,
            "comparisons": payloads,
            "level_shifts": out["level_shifts"],
            "anomalies": out["anomalies"],
            "min_consecutive_periods": out["min_consecutive_periods"],
            "adjacency_note": out["adjacency_note"]}


@app.get("/activities/series")
def get_series_enrolment(org: Organisation = Depends(current_org),
                         db: Session = Depends(get_db)):
    """How much of the inventory is enrolled in period-over-period screening.

    An unenrolled row is not a clean one — it is simply not looked at.
    """
    from .services.series_screen import enrolment
    return JSONResponse(enrolment(db, org.id))


@app.get("/reports/series_screen")
def get_series_screen(current_period_id: int, baseline_period_id: int,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """Screen one reporting period against a baseline, series by series.

    The GHG Protocol Corporate Standard ch.7 rule — "changes of over 10 percent
    from year to year may warrant further investigation" — applied as a robust band
    on the LOG RATIO rather than a flat 10%, because weather and occupancy alone
    move a heating series further than that. A z-score is not used: it is bounded
    at (n-1)/sqrt(n) and cannot exceed 3 at ten or fewer points.
    """
    from .services.series_screen import compare
    result = compare(db, org.id, current_period_id, baseline_period_id)
    if not result.get("available") and result.get("status") == "period_not_found":
        raise HTTPException(status_code=404, detail=result["reason"])
    return JSONResponse(result)


# --- Pre-calculation screening: the assurance exception register -------------

@app.post("/activities/screen")
def run_screening(materiality_pct: float = 5.0, trivial_floor_pct: float = 0.25,
                  org: Organisation = Depends(current_org),
                  db: Session = Depends(get_db)):
    """Screen this organisation's activity data and update the exception register.

    Findings are keyed by a stable hash of the check and the activities it
    concerns, so re-screening UPDATES rather than duplicates and a disposition made
    earlier still attaches. A defect that has gone away is marked superseded, never
    deleted — ISAE 3410 para 69 forbids discarding engagement documentation.
    """
    from .services.screening import screen
    if not (0 < materiality_pct <= 100):
        raise HTTPException(status_code=400, detail="materiality_pct must be in (0, 100]")
    if not (0 <= trivial_floor_pct < materiality_pct):
        raise HTTPException(
            status_code=400,
            detail="trivial_floor_pct must be >= 0 and below materiality_pct — "
                   "'clearly trivial' is a different, smaller order of magnitude than "
                   "'not material' (ISAE 3410 A112)")
    return JSONResponse(screen(db, org.id, materiality_pct=materiality_pct,
                               trivial_floor_pct=trivial_floor_pct))


@app.get("/activities/findings")
def list_findings(request: Request, status: Optional[str] = None,
                  severity: Optional[str] = None, check_code: Optional[str] = None,
                  limit: Optional[int] = None, offset: Optional[int] = None,
                  org: Organisation = Depends(current_org),
                  db: Session = Depends(get_db)):
    """The exception register: every live finding with its expectation and threshold.

    PAGINATED (default 100); `summary` counts the whole register, not the page.
    """
    from .models import ActivityFinding
    from .services.screening import finding_view, summary
    q = db.query(ActivityFinding).filter(ActivityFinding.organisation_id == org.id)
    if status:
        q = q.filter(ActivityFinding.status == status)
    if severity:
        q = q.filter(ActivityFinding.severity == severity)
    if check_code:
        q = q.filter(ActivityFinding.check_code == check_code)
    from .services.pagination import next_link_headers, page_block, page_of_query
    limit, offset = _page_args(limit, offset)
    page = page_of_query(q.order_by(ActivityFinding.id), limit, offset)
    return JSONResponse({"summary": summary(db, org.id),
                         "page": page_block(page, limit, offset),
                         "findings": [finding_view(r) for r in page["rows"]]},
                        headers=next_link_headers(request, page))


@app.post("/activities/findings/{finding_id}/dispose")
def dispose_finding(finding_id: int, request: Request,
                    body: Optional[DisposeFindingBody] = None,
                    status: str = Query(...), reason_code: str = Query(...),
                    principal: "Principal" = Depends(current_principal),
                    db: Session = Depends(get_db)):
    """Record a disposition: corrected, or accepted with a reason.

    A bare acknowledgement is refused. PCAOB Staff Audit Practice Alert No. 11:
    "Verifying that a review was signed off provides little or no evidence by
    itself about the control's effectiveness." A disposition needs a reason code
    from the closed vocabulary AND a substantive note saying what was investigated
    and concluded.

    Depends on `current_principal`, not `current_org`, because accepting a misstatement
    uncorrected is a judgement ISSA 5000 para 161 has the file record — and "who decided"
    is half of it. Same authorisation as before: `current_org` is a wrapper over this.
    """
    from .services.attribution import actor_fields
    from .services.screening import dispose
    org = principal.org
    _reject_narrative_query_params(request, "note")
    note = _require_body(body, "note").note
    actor, actor_user_id = actor_fields(principal)
    result = dispose(db, org.id, finding_id, status=status,
                     reason_code=reason_code, note=note,
                     actor=actor, actor_user_id=actor_user_id)
    if result["disposed"]:
        return JSONResponse(result)
    if "not found" in result["reason"]:
        raise HTTPException(status_code=404, detail=result["reason"])
    raise HTTPException(status_code=400, detail=result["reason"])


@app.get("/reports/screening")
def get_screening_report(run_id: Optional[int] = None,
                         org: Organisation = Depends(current_org),
                         db: Session = Depends(get_db)):
    """The screening state frozen onto a run, with its blockers and warnings.

    A run computed before screening existed returns the legacy branch and is never
    retroactively blocked — the same anti-cliff rule the residual-mix and Scope 3
    temporal gates use.
    """
    from .services.screening import completeness
    if run_id is not None:
        run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                              CalculationRun.organisation_id == org.id).first()
    else:
        run = db.query(CalculationRun).filter(CalculationRun.organisation_id == org.id)\
            .order_by(CalculationRun.id.desc()).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run not found for this organisation")
    return JSONResponse(completeness(db, run))


# --- PACT Pathfinder (WBCSD) product carbon footprint exchange ---------------
# The consume side: a supplier's PCF, validated against the v3 Technical
# Specifications and stored verbatim, so it can later replace an industry-average
# factor with primary data.

@app.post("/pact/footprints/import")
def import_product_footprint(request: Request,
                             direction: str = "received",
                             source_url: Optional[str] = None,
                             org: Organisation = Depends(current_org),
                             db: Session = Depends(get_db),
                             body: bytes = Depends(_request_body)):
    """Import a PACT v3 ProductFootprint document (JSON body).

    A non-conforming document is REFUSED with its errors, never stored and flagged:
    a stored footprint is exactly what later becomes a primary-data factor, and a
    flag is not a barrier once the row exists.

    `503` with `holder_check_completed: false`: the document IS stored, but the check
    after the commit — supersession both ways, and the look for PACT partners to notify —
    did not complete. Re-importing the identical document retries it.
    """
    from .services.pact_store import import_footprint
    result = import_footprint(db, org.id, body, direction=direction,
                              source_url=source_url,
                              event_source=f"//{request.url.netloc}/3/events")
    if result.get("holder_check_completed") is False:
        # Stored (or already held), but the post-commit pass — supersession both ways and
        # the look for partners to notify — failed. Not a 200: an automated client
        # retries a non-2xx, and an identical re-import runs the pass again.
        return JSONResponse(result, status_code=503)
    if result.get("stored"):
        return result
    if result.get("idempotent"):
        return JSONResponse(result, status_code=200)
    # Distinguish a protocol violation (same id, different content) from a plain
    # validation failure: the caller must do different things about each.
    status = 409 if result.get("incoming_content_hash") else 422
    return JSONResponse(result, status_code=status)


@app.get("/pact/footprints")
def get_product_footprints(request: Request, direction: Optional[str] = None,
                           status: Optional[str] = None,
                           product_id: Optional[str] = None,
                           limit: Optional[int] = None, offset: Optional[int] = None,
                           org: Organisation = Depends(current_org),
                           db: Session = Depends(get_db)):
    """Footprints this organisation holds, newest first. PAGINATED (default 100).

    `data` keeps its name and element shape; the `page` block is additive.
    """
    from .services.pact_store import list_footprints_page
    from .services.pagination import next_link_headers, page_block
    limit, offset = _page_args(limit, offset)
    page = list_footprints_page(db, org.id, direction=direction, status=status,
                                product_id=product_id, limit=limit, offset=offset)
    return JSONResponse({"data": page["rows"],
                         "page": page_block(page, limit, offset)},
                        headers=next_link_headers(request, page))


@app.get("/pact/footprints/{footprint_id}")
def get_product_footprint(footprint_id: int, include_document: bool = False,
                          org: Organisation = Depends(current_org),
                          db: Session = Depends(get_db)):
    """One held footprint. ``include_document`` returns the verbatim bytes as
    received — the evidence an assuror asks for, not our reconstruction of it."""
    from .models import ProductFootprint
    from .services.pact_store import footprint_view
    row = db.query(ProductFootprint).filter(
        ProductFootprint.id == footprint_id,
        ProductFootprint.organisation_id == org.id).first()
    if row is None:
        raise HTTPException(status_code=404,
                            detail="footprint not found for this organisation")
    return JSONResponse(footprint_view(row, include_document=include_document))


@app.post("/pact/footprints/{footprint_id}/materialise")
def materialise_pact_factor(footprint_id: int,
                            category: Optional[str] = None,
                            subcategory: Optional[str] = None,
                            org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db)):
    """Turn a held supplier footprint into a supplier-specific emission factor.

    The factor is an ordinary EmissionFactor with method_type='supplier_specific',
    so every existing mechanism applies to it unchanged — the pedigree reliability
    indicator (1, the best, against 5 for spend-based), the narrowed Monte Carlo
    interval, the primary-data share, the GWP-vintage guard and the frozen per-line
    lineage. No special case was added to the calculation engine.
    """
    from .models import ProductFootprint
    from .services.pact_factor import materialise
    row = db.query(ProductFootprint).filter(
        ProductFootprint.id == footprint_id,
        ProductFootprint.organisation_id == org.id).first()
    if row is None:
        raise HTTPException(status_code=404,
                            detail="footprint not found for this organisation")
    result = materialise(db, row, category=category, subcategory=subcategory)
    if result.get("materialised") or result.get("idempotent"):
        return JSONResponse(result)
    return JSONResponse(result, status_code=422)


@app.get("/pact/footprints/{footprint_id}/materialisation")
def preview_pact_factor(footprint_id: int,
                        org: Organisation = Depends(current_org),
                        db: Session = Depends(get_db)):
    """Whether a footprint can become a factor, and what that factor would be —
    without writing anything."""
    from .models import ProductFootprint
    from .services.pact_factor import materialisation_verdict
    row = db.query(ProductFootprint).filter(
        ProductFootprint.id == footprint_id,
        ProductFootprint.organisation_id == org.id).first()
    if row is None:
        raise HTTPException(status_code=404,
                            detail="footprint not found for this organisation")
    return JSONResponse(materialisation_verdict(db, row))


@app.post("/pact/factors/{factor_id}/bind")
def bind_pact_factor(factor_id: int, activity_ids: str = Query(...),
                     _p: "Principal" = Depends(current_principal),
                     db: Session = Depends(get_db)):
    """Bind activities to a materialised supplier factor. `activity_ids` is a
    comma-separated list, bound ALL OR NOTHING like every explicit `activity_ids`:
    400 for anything but decimal integers (a typo like "1_0" is not read as 10), 404
    when one is not this organisation's activity, 400 naming each whose unit cannot
    convert to the footprint's — and in each case nothing is bound.

    An explicit per-activity decision, never an automatic name match: the buyer
    knows which purchase the supplier's product is, and a fuzzy match would put
    someone else's footprint on a line with nothing in the result to reveal it.
    """
    from .services.pact_factor import bind_activities
    org = _p.org
    ids = _named_activity_ids(db, org.id, activity_ids)
    result = bind_activities(db, org.id, factor_id, ids,
                             actor=_p.actor,
                             actor_user_id=_p.user.id if _p.user else None)
    if result.get("reason") and result["bound"] == 0 and "not a materialised" in result["reason"]:
        raise HTTPException(status_code=404, detail=result["reason"])
    if result.get("withdrawn"):
        _refuse(409, result["reason"],
                **{k: v for k, v in result["withdrawn"].items() if k != "reason"})
    if result["skipped"]:
        _refuse(400, result["reason"], skipped=result["skipped"][:50],
                not_bound=len(result["skipped"]))
    return JSONResponse(result)


@app.post("/pact/validate")
def validate_product_footprint(direction: str = "received",
                               org: Organisation = Depends(current_org),
                               raw: bytes = Depends(_request_body)):
    """Validate a document against the v3 spec WITHOUT storing it.

    Errors block an import; warnings do not. Useful before publishing one of your
    own footprints to a customer: `direction=published` answers as that import would,
    refusing a JSON-number quantity a received footprint is only warned of.
    """
    from .services.pact import parse_document, validate
    if direction not in ("received", "published"):
        raise HTTPException(status_code=422,
                            detail="direction must be 'received' or 'published'")
    doc, err = parse_document(raw)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return JSONResponse(validate(doc, direction=direction))


# --- Hourly Scope 2 (proposed GHG Protocol revision: temporal matching) -------
# A PARALLEL method beside the annual location/market figures. Nothing here feeds
# compute_co2e, so an organisation with no hourly data is unaffected in every way.

@app.post("/hourly/certificates")
def create_granular_certificate(
        issuer: str = Query(...), certificate_ref: str = Query(...),
        production_start: str = Query(...), production_end: str = Query(...),
        kwh: float = Query(...), grid_region: str = Query(...),
        technology: Optional[str] = None, production_device_id: Optional[str] = None,
        kg_co2e_per_kwh: float = 0.0,
        org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Register an hourly energy attribute certificate (EnergyTag-shaped).

    The production window is stored in UTC: an explicit offset is converted, a value
    with no offset is read as UTC. Stored as given, "13:00+02:00" was matched at 13:00
    UTC, two hours late — and the window's SQL check compared the strings, not the
    instants. A window off the hour is accepted (sub-hourly certificates exist) and
    apportioned at an even rate over the time it covers; one longer than a day is 422
    (a market instrument's). Issuer and reference are stored stripped and composed
    (NFC), at most 255 characters each, the issuer compared without case: one certificate
    is one row however it is spelled, across organisations
    (services.hourly_certificate_register, hourly_bounds).
    """
    from .services import hourly_certificate_register as certificates
    from .services.calc import _utcnow_iso
    try:
        c = certificates.register(
            db, org.id, issuer=issuer, certificate_ref=certificate_ref,
            production_start=production_start, production_end=production_end, kwh=kwh,
            grid_region=grid_region, technology=technology,
            production_device_id=production_device_id, kg_co2e_per_kwh=kg_co2e_per_kwh,
            now=_utcnow_iso())
    except certificates.Refused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)
    return {"id": c.id, "issuer": c.issuer, "certificate_ref": c.certificate_ref,
            "kwh": c.kwh, "grid_region": c.grid_region,
            "production_start": c.production_start, "production_end": c.production_end}


@app.post("/hourly/certificates/{certificate_id}/retire")
def retire_granular_certificate(certificate_id: int, reporting_period_id: int = Query(...),
                                org: Organisation = Depends(current_org),
                                db: Session = Depends(get_db)):
    """Retire a certificate against ONE reporting period, one its production falls in.

    Retirement is the double-counting guard and it is one-way: a certificate already
    retired against a different period cannot be re-retired, because that is exactly
    the claim the guard exists to prevent; two retirements at once cannot both land. An
    undated period, or one the certificate's window misses, is 409: retired there, the
    certificate would count in no period's report.
    """
    from .services import hourly_certificate_register as certificates
    from .services.calc import _utcnow_iso
    try:
        return certificates.retire(db, org.id, certificate_id, reporting_period_id,
                                   now=_utcnow_iso())
    except certificates.Refused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@app.post("/hourly/certificates/{certificate_id}/withdraw")
def withdraw_granular_certificate(certificate_id: int, request: Request,
                                  body: Optional[CertificateWithdrawalBody] = None,
                                  principal: "Principal" = Depends(current_principal),
                                  db: Session = Depends(get_db)):
    """Withdraw a certificate registered in error, while it is not retired or its
    retirement counts in no period. JSON body: a REQUIRED non-blank `reason`.

    Its row is deleted, so no report reads it and the same issuer and reference may be
    registered again; what it was, who withdrew it and why are kept (GET
    /hourly/certificate_withdrawals). A retirement that counts is a claim made in its
    period's report: 409, also when it was retired after this request read it.
    """
    from .services import hourly_certificate_register as certificates
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "reason")
    reason = _require_body(body, "reason").reason
    actor, actor_user_id = actor_fields(principal)
    try:
        return certificates.withdraw(db, principal.org.id, certificate_id, reason=reason,
                                     actor=actor, actor_user_id=actor_user_id,
                                     now=_utcnow_iso())
    except certificates.Refused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@app.post("/hourly/loads")
def upload_hourly_load(file: UploadFile = File(...),
                       org: Organisation = Depends(current_org),
                       db: Session = Depends(get_db)):
    """Upload metered hourly consumption. CSV: hour_start,kwh,grid_region[,metering_point].

    `hour_start` is the START of a UTC hour. An explicit offset is converted
    ("13:00+02:00" is 11:00 UTC); a value with NO offset is read as UTC, and
    `read_as_utc` counts those rows so a file exported in local time is visible. Every
    spelling of one hour is stored as ONE row: "…T00:00:00", "…T00:00:00Z", "…T00:00Z"
    and "…+00:00" are the same hour, and a later upload of any of them replaces it. A
    row that does not start on a UTC hour (a 15-minute interval; a local hour in a
    half-hour zone) or has no time of day is refused: sum sub-hourly data to the hour
    first, or import the utility's Green Button file, which checks each hour is complete.
    An hour named twice for one meter in the same file is refused on both rows.

    A row that cannot be parsed is REJECTED and reported, never coerced to zero — an
    hour silently scored as zero load would count as perfectly matched. Capped at
    MAX_UPLOAD_BYTES and MAX_UPLOAD_ROWS, like the activity upload.

    `metering_point` and `grid_region` are stored as the text in the file: "007" is
    meter "007", "NA" is meter "NA" (and region "NA" Namibia), and a meter column with a
    blank cell does not turn "1001" into "1001.0". Only a blank metering_point cell
    means the default meter; a placeholder grid_region ("N/A", "null") is missing. A row
    whose metering_point the meter register would refuse (over 1,024 characters or 2,660
    bytes, or a control character) is rejected: load under it could never be checked
    against the register. A file holding a NUL byte, whose header names a column twice or
    lacks one of the three required columns, or whose first row is wider than its header,
    is refused (400) and nothing in it stored: the activity upload's rules, one reader.
    """
    from .services.csv_identifiers import (UploadRefused, read_upload_csv, region_cell,
                                           text_cell)
    from .services.hourly_load_store import store_csv_rows
    raw = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
    try:
        df = read_upload_csv(raw, text_columns={"metering_point", "grid_region"},
                             required={"hour_start", "kwh", "grid_region"})
    except UploadRefused as exc:
        _refuse(400, str(exc), **exc.context)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"could not parse CSV: {exc}")
    if len(df) > MAX_UPLOAD_ROWS:
        raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_UPLOAD_ROWS} rows")
    # hour_start is read with pandas' default missing values, so an empty cell is NaN —
    # TRUTHY, so `x or ""` would yield "nan" (_csv_str). The two identifier columns are
    # read as text (csv_identifiers): a blank cell is "". A meter may be named "NA" or
    # "None"; a grid_region of "N/A", "None", "null" ... names no region and is refused
    # as missing, as it always was — but "NA" is Namibia.
    records = [(int(i), _csv_str(row.get("hour_start")), row.get("kwh"),
                region_cell(row.get("grid_region")),
                text_cell(row.get("metering_point")) or "default")
               for i, row in df.iterrows()]
    # The store replaces an hour it finds and inserts one it does not: looked for after
    # the wait (on PostgreSQL), an hour of an unfinished load of the sample data is
    # replaced, not stored a second time beside it.
    from .services.demo_sample import wait_for_a_load
    wait_for_a_load(db, org.id)
    result = store_csv_rows(db, org.id, records, file.filename)
    db.commit()
    return {"accepted": result["accepted"], "replaced": result["replaced"],
            "rejected": len(result["rejected"]), "rejections": result["rejected"][:50],
            "read_as_utc": result["read_as_utc"],
            "note": "Rejected rows are NOT stored as zero-load hours; they are absent, "
                    "and the matching report counts the resulting hour gap. Each row is "
                    "stored under its UTC hour; read_as_utc counts rows that gave no "
                    "offset and were therefore read as UTC."}


@app.post("/hourly/loads/green_button")
def upload_green_button_load(file: UploadFile = File(...),
                             grid_region: Optional[str] = Query(None),
                             metering_point: Optional[str] = Query(None),
                             register_meters: bool = Query(False),
                             active_from: Optional[str] = Query(None),
                             principal: "Principal" = Depends(current_principal),
                             db: Session = Depends(get_db)):
    """Import a utility's Green Button "Download My Data" file (NAESB ESPI Atom XML).

    `grid_region` is REQUIRED: ESPI carries no grid region, and a load row without one
    can never be matched. `metering_point` defaults to the UsagePoint's host-qualified
    href; an hour stored from a DIFFERENT source under that name is refused, not
    replaced, unless `metering_point` is given — naming the meter is how a caller says
    two sources are the same meter. `replaced` counts every hour that overwrote one.

    Only forward electricity energy in complete UTC hours is stored, through the same
    row rule as the CSV upload. Everything else — export, net, demand, cumulative
    registers, partial or overlapping hours — is reported, never stored as zero. A file
    that yields no storable hour is refused (422) with the reasons, and stores nothing.

    THE METER REGISTER. `meter_register` says whether the organisation has one and, for
    each metering point stored, its standing relative to the hours stored there:
    `registered`, `registered_for_other_dates` or `not_registered`. The hourly report
    matches load to registered meters exactly by metering point (and entity, which
    Green Button load never carries), so with a register a point that is not registered
    is named in `warning` exactly as stored. `register_meters=true` registers every
    stored point not yet registered, with no entity and `active_from` (YYYY-MM-DD,
    validated as POST /hourly/meters validates it) if given, in the import's own
    transaction: a refused file registers nothing, a refused source is never registered,
    and a point already registered is reported, never a 409. With no `active_from` the
    register expects the meter in every earlier period too, so an earlier period with no
    load for it has its total withheld; the response says so. `active_from` without
    `register_meters=true`, or after a day the file stores for a point it would register,
    is refused and nothing is stored. A withdrawn meter is not in the register: its point
    reads `not_registered`, and `register_meters=true` registers it again as a new meter.
    Each meter registered here gets its `registered` revision (GET /hourly/meters/{id}/
    history) naming who imported it and that a Green Button import registered it. Same
    write gate as the other hourly writes.
    """
    from .services import hourly_meter_register as register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    from .services.green_button import MAX_BYTES, GreenButtonError
    from .services.green_button_import import import_green_button
    region = (grid_region or "").strip()
    if not region:
        raise HTTPException(
            status_code=400,
            detail="grid_region is required: the Green Button (ESPI) format does not carry "
                   "the grid region, and load without one can never be matched to a "
                   "certificate")
    if active_from is not None and not register_meters:
        raise HTTPException(status_code=400, detail=(
            "active_from applies only to meters this import registers: pass "
            "register_meters=true with it, or leave it out"))
    try:
        start = register.parse_day(active_from, "active_from")
    except register.RegisterRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)
    raw = file.file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"upload exceeds {MAX_BYTES} bytes; "
                            "download a shorter date range from the utility")
    actor, actor_user_id = actor_fields(principal)
    # It decides each source and hour by what the meters already hold, as the CSV upload
    # does: looked at after the wait (on PostgreSQL), so an unfinished load of the sample
    # data is seen.
    from .services.demo_sample import wait_for_a_load
    wait_for_a_load(db, principal.org.id)
    try:
        report = import_green_button(
            db, principal.org.id, raw, filename=file.filename, grid_region=region,
            metering_point=(metering_point or "").strip() or None,
            registration=({"active_from": start, "actor": actor,
                           "actor_user_id": actor_user_id, "source_file": file.filename,
                           "now": _utcnow_iso()} if register_meters else None))
    except GreenButtonError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Green Button file refused: {exc}")
    except register.RegisterRefused as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status,
                            detail=f"nothing imported or registered: {exc.detail}")
    if not report["accepted"]:
        db.rollback()
        _refuse(422, "nothing imported: " + report["nothing_imported_reason"], **report)
    db.commit()
    return report


@app.post("/reference/hourly_grid_intensity")
def add_hourly_grid_intensity(grid_region: str = Query(...), hour_start: str = Query(...),
                              kg_co2e_per_kwh_average: float = Query(...),
                              source: str = Query(...),
                              kg_co2e_per_kwh_residual: Optional[float] = None,
                              version: str = "1",
                              _: None = Depends(require_admin),
                              db: Session = Depends(get_db)):
    """Reference intensity for one region-hour: grid average and residual mix.

    ADMIN-GATED. HourlyGridIntensity has no tenant column and the matcher takes the
    highest id per (hour, region), so an unguarded write let any tenant replace the
    intensity in force for everyone — a multiplier on a reported Scope 2 figure, not
    merely on an uncertainty band.
    """
    from sqlalchemy.exc import IntegrityError
    from .models import HourlyGridIntensity
    from .services import hourly_certificate_register as certificates
    from .services.calc import _utcnow_iso
    from .services.hourly_bounds import intensity_refusal
    from .services.hourly_time import hour_start_key
    # Stored under the canonical UTC hour, like a load row: "…T00:00:00Z" is the same
    # region-hour-source-version as "…T00:00:00", so the unique key refuses it instead
    # of a second spelling silently replacing the rate in force. A half-hourly value
    # ("00:30") is not the hour's rate and is refused rather than allowed to stand in.
    # The region likewise, as the matcher reads it: "gb" and " GB" are GB.
    try:
        grid_region = certificates.region(grid_region, "grid_region")
    except certificates.Refused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)
    _refuse_too_long("source", source, certificates.MAX_REGION_CHARS)
    _refuse_too_long("version", version, certificates.MAX_REGION_CHARS)
    key, why = hour_start_key(hour_start)
    if key is None:
        if why["reason"] == "unparseable hour_start":
            raise HTTPException(status_code=400,
                                detail="hour_start must be an ISO-8601 datetime")
        raise HTTPException(status_code=400, detail=(
            f"{why['reason']}: {hour_start!r}. Intensity is stored per UTC hour; publish "
            f"the hour's own figure (average sub-hourly values to the hour first)."))
    for nm, v in (("kg_co2e_per_kwh_average", kg_co2e_per_kwh_average),
                  ("kg_co2e_per_kwh_residual", kg_co2e_per_kwh_residual)):
        refused = intensity_refusal(nm, v)
        if refused:
            raise HTTPException(status_code=400, detail=refused)
    if (kg_co2e_per_kwh_residual is not None
            and kg_co2e_per_kwh_residual + 1e-9 < kg_co2e_per_kwh_average):
        # Residual strips out attributes other purchasers already claimed, so it can
        # never be below the average. A lower value is proof of a wrong row.
        raise HTTPException(
            status_code=400,
            detail="residual intensity below the grid average is arithmetically "
                   "impossible — the residual mix has other purchasers' clean "
                   "attributes removed and is always >= the average")
    row = HourlyGridIntensity(
        grid_region=grid_region, hour_start=key,
        kg_co2e_per_kwh_average=kg_co2e_per_kwh_average,
        kg_co2e_per_kwh_residual=kg_co2e_per_kwh_residual,
        source=source, version=version, created_at=_utcnow_iso())
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if not certificates.refused_by(exc, certificates.INTENSITY_KEYS,
                                       certificates.SQLITE_INTENSITY_KEYS):
            raise
        raise HTTPException(status_code=409, detail=(
            f"intensity for {grid_region!r} at {key} from source {source!r} version "
            f"{version!r} is already registered; publish a new version to change it"))
    db.refresh(row)
    return {"id": row.id, "grid_region": row.grid_region, "hour_start": row.hour_start}


@app.post("/hourly/deliverability_links")
def create_deliverability_link(request: Request, from_region: str = Query(...),
                               to_region: str = Query(...), basis: str = Query(...),
                               body: Optional[DeliverabilityLinkBody] = None,
                               org: Organisation = Depends(current_org),
                               db: Session = Depends(get_db)):
    """Declare that certificates from one region are physically deliverable to another.
    The regions are stored as the matcher reads them (stripped, upper case), never blank;
    a pair already declared is 409 naming its link."""
    from .services import hourly_certificate_register as certificates
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "rationale")
    rationale = body.rationale if body else None
    try:
        link = certificates.declare_link(db, org.id, from_region=from_region,
                                         to_region=to_region, basis=basis,
                                         rationale=rationale, now=_utcnow_iso())
    except certificates.Refused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)
    return {"id": link.id, "from_region": link.from_region, "to_region": link.to_region}


@app.post("/hourly/meters")
def register_hourly_meter(request: Request, metering_point: Optional[str] = Query(None),
                          entity_id: Optional[int] = Query(None),
                          active_from: Optional[str] = Query(None),
                          active_to: Optional[str] = Query(None),
                          body: Optional[HourlyMeterBody] = None,
                          principal: "Principal" = Depends(current_principal),
                          db: Session = Depends(get_db)):
    """Register a metering point the organisation HAS, so hourly coverage can see it
    when it sends nothing.

    Hourly Scope 2 learns of a meter from its load rows, so a meter with no row in a
    period was invisible and the period read complete without it. Once any meter is
    registered, every registered meter active during part of a period is expected in
    every hour of it (as a meter with load is): one that sent nothing is listed as short
    and the total is withheld. A meter with load that is not registered keeps its load
    and is flagged, and the period's meter set is then `register_incomplete`, not
    verified. With no register, nothing is withheld and every statement of completeness
    says `meter_set: "not_verified"`.

    `metering_point` is the id as the load rows store it, entity as they store it (CSV
    and Green Button uploads store no entity, so leave `entity_id` out to match them). A
    Green Button import names each point it stored and registers them exactly as stored
    with `register_meters=true` (POST /hourly/loads/green_button), so its long derived
    href need not be copied here by hand.
    `active_from` / `active_to` are inclusive days, YYYY-MM-DD; with no `active_from`
    the meter is expected in every period up to `active_to`. `label` travels in the JSON
    body. Same write gate as the other hourly configuration writes.

    Who registered it is recorded as the meter's first revision (GET
    /hourly/meters/{id}/history). A registration that is wrong is corrected (POST
    /hourly/meters/{id}/correct) or, if it was never the organisation's meter, withdrawn
    (POST /hourly/meters/{id}/withdraw); a withdrawn meter holds no point, so the same
    point and entity can be registered again.
    """
    from .services import hourly_meter_register as register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "label")
    actor, actor_user_id = actor_fields(principal)
    try:
        return register.register(
            db, principal.org.id, metering_point=metering_point, entity_id=entity_id,
            label=body.label if body else None, active_from=active_from,
            active_to=active_to, actor=actor, actor_user_id=actor_user_id,
            now=_utcnow_iso())
    except register.RegisterRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@app.post("/hourly/meters/{meter_id}/retire")
def retire_hourly_meter(meter_id: int, active_to: Optional[str] = Query(None),
                        principal: "Principal" = Depends(current_principal),
                        db: Session = Depends(get_db)):
    """Record a meter's last active day (inclusive, YYYY-MM-DD). Never deletes: a period
    the meter was active in still expects it, and a later one does not. Calling it again
    moves the day and returns the one it replaced (`previous_active_to`). Each call is a
    `retired` revision naming who made it. To un-retire, correct `active_to` to null
    (POST /hourly/meters/{id}/correct). A withdrawn meter is 409, and so is one another
    request changed after this one read it: nothing is changed."""
    from .services import hourly_meter_corrections as corrections
    from .services import hourly_meter_register as register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    actor, actor_user_id = actor_fields(principal)
    try:
        return corrections.retire(db, principal.org.id, meter_id, active_to=active_to,
                                  actor=actor, actor_user_id=actor_user_id,
                                  now=_utcnow_iso())
    except register.RegisterRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


def _meter_body_only(request: Request, fields) -> None:
    """A correction reads its fields from the JSON body alone, where absent, null and a
    value mean three different things. One sent in the query string would be ignored
    while the write reported success, so it is refused."""
    stray = sorted(f for f in fields if f in request.query_params)
    if stray:
        raise HTTPException(status_code=400, detail=(
            f"send {', '.join(stray)} in the JSON body, not the query string: this "
            f"endpoint reads only its body, where a field absent is untouched and a field "
            f"sent as null is cleared"))


@app.post("/hourly/meters/{meter_id}/correct")
def correct_hourly_meter(meter_id: int, request: Request,
                         body: Optional[HourlyMeterCorrectionBody] = None,
                         principal: "Principal" = Depends(current_principal),
                         db: Session = Depends(get_db)):
    """Correct a meter registration: a mistyped metering point, the wrong entity, a
    wrong first or last active day, or a label.

    JSON body: any of `metering_point`, `entity_id`, `label`, `active_from`,
    `active_to`, and a REQUIRED non-blank `reason`. A field present is set; present as
    null it is cleared (`active_to: null` un-retires the meter and clears `retired_at`;
    `entity_id: null` means no entity; `metering_point` cannot be cleared); a field
    absent is untouched. Values are validated as registration validates them.

    Refused, changing nothing: nothing would change (400); the window inverts (400); the
    corrected point and entity are another live registration (409); the entity is not
    this organisation's (404); the meter is not this organisation's (404); the meter was
    withdrawn (409); another request changed the meter after this one read it (409).

    The hourly report is computed live, so a correction changes the report for every
    period the meter's days touch, past ones included. Each correction is a revision
    with who made it, why, and every changed field before and after (GET
    /hourly/meters/{id}/history); the response carries the meter, `changes` and
    `revision_id`. Same write gate as the other hourly configuration writes.
    """
    from .services import hourly_meter_corrections as corrections
    from .services import hourly_meter_register as register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "reason", "label")
    _meter_body_only(request, corrections.CORRECTABLE)
    actor, actor_user_id = actor_fields(principal)
    fields = ({k: getattr(body, k) for k in body.model_fields_set if k != "reason"}
              if body is not None else {})
    try:
        return corrections.correct(
            db, principal.org.id, meter_id, fields=fields,
            reason=body.reason if body is not None else None, actor=actor,
            actor_user_id=actor_user_id, now=_utcnow_iso())
    except register.RegisterRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@app.post("/hourly/meters/{meter_id}/withdraw")
def withdraw_hourly_meter(meter_id: int, request: Request,
                          body: Optional[HourlyMeterWithdrawalBody] = None,
                          principal: "Principal" = Depends(current_principal),
                          db: Session = Depends(get_db)):
    """Withdraw a registration made in error: a meter that was never this organisation's,
    or a duplicate under another spelling. JSON body: a REQUIRED non-blank `reason`.

    A withdrawn meter is in no period's register: no period expects it, and load under
    its point is judged as if it had never been registered. Its row stays, listed by GET
    /hourly/meters with `withdrawn_at` and `withdrawal_reason`, and so does its history.
    Withdrawal is final (a second one, a correction or a retirement is 409, also when it
    read the meter before the withdrawal), and the meter holds no point: the same point
    and entity can be registered again. A meter that existed and stopped is retired, not
    withdrawn. Same write gate as the other hourly configuration writes.
    """
    from .services import hourly_meter_corrections as corrections
    from .services import hourly_meter_register as register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "reason")
    actor, actor_user_id = actor_fields(principal)
    try:
        return corrections.withdraw(
            db, principal.org.id, meter_id,
            reason=body.reason if body is not None else None, actor=actor,
            actor_user_id=actor_user_id, now=_utcnow_iso())
    except register.RegisterRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@app.get("/hourly/meters/{meter_id}/history")
def hourly_meter_history(meter_id: int, org: Organisation = Depends(current_org),
                         db: Session = Depends(get_db)):
    """Every recorded change to one meter registration, oldest first: registered,
    retired, corrected, withdrawn, each with who made it (`actor`, `actor_user_id`),
    when (`at`) and each changed field before and after (`changes`). A correction or a
    withdrawal also says why (`reason`), as it must. A registration or a retirement asks
    for no reason: its `reason` is null, except a registration made by a Green Button
    import, which names the import.

    A meter registered before the register kept a history has no `registered` revision:
    `history_complete` is false and `history_incomplete_reason` says what is missing,
    rather than the history appearing to start at its first correction."""
    from .services import hourly_meter_corrections as corrections
    from .services import hourly_meter_register as register
    try:
        return corrections.history(db, org.id, meter_id)
    except register.RegisterRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@app.get("/reports/hourly_scope2")
def get_hourly_scope2(reporting_period_id: int, include_hours: bool = False,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """Hourly temporal matching for one reporting period.

    The CFE score and the matched/unmatched split over the load data that exists, the
    period's hourly market-based emissions (withheld unless every meter with load in
    the period has a row in every hour of it, and every hour is priced; a meter that
    drew nothing in an hour is completed with an explicit 0 kWh row), hour coverage
    per meter, and every reason a certificate did not count. A PARALLEL method: the
    annual location and market figures on the run are untouched. A report with no load
    to score still checks the meter register for the period and names each registered
    meter it expected; one in which no registered meter was active and no meter has
    load says `meter_set: "no_registered_meter_in_period"` (nothing was checked, so it
    is never read as verified); a period that cannot be scoped says `meter_set: null`.
    """
    from .services.hourly_scope2 import match
    result = match(db, org.id, reporting_period_id)
    if not include_hours:
        result.pop("hours", None)
    return JSONResponse(with_guidance(result))


@app.get("/assurance/evidence_pack")
def get_evidence_pack(run_id: Optional[int] = None, max_lines: int = 5000,
                      uncertainty_iterations: int = 10000,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """The assurance working-paper file for one run, assembled and hash-stamped.

    Inventory statement, reporting period, organisational boundary, transaction
    detail with full factor lineage, factor register, mapping decisions,
    completeness controls, data quality and uncertainty, methodology versions, and
    readiness with the applicable assurance standard — all from frozen run state,
    so the same run yields the same ``content_hash`` years later.

    ``evidence_gaps`` names, with reasons, what an ISAE 3410 / ISSA 5000 file
    expects that this platform cannot produce — reviewer identity, override
    before/after values, GL coding. A pack that omitted them would read as
    complete to the one person who most needs to know it is not.
    """
    from .services.evidence_pack import build_evidence_pack
    if not (1 <= max_lines <= 100000):
        raise HTTPException(status_code=400, detail="max_lines must be 1..100000")
    if not (1000 <= uncertainty_iterations <= 200000):
        raise HTTPException(status_code=400,
                            detail="uncertainty_iterations must be 1000..200000")
    if run_id is not None:
        run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                              CalculationRun.organisation_id == org.id).first()
    else:
        run = db.query(CalculationRun).filter(CalculationRun.organisation_id == org.id)\
            .order_by(CalculationRun.id.desc()).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run not found for this organisation")
    return JSONResponse(build_evidence_pack(
        db, run, max_lines=max_lines, uncertainty_iterations=uncertainty_iterations))


@app.get("/reports/uncertainty")
def get_uncertainty_report(run_id: Optional[int] = None,
                           method: str = "location",
                           correlation: str = DEFAULT_CORRELATION,
                           iterations: int = DEFAULT_ITERATIONS,
                           confidence: float = 0.95,
                           top_n: int = 10,
                           include_crosswalk: bool = False,
                           org: Organisation = Depends(current_org),
                           db: Session = Depends(get_db)):
    """Run-scoped alias of /runs/{run_id}/uncertainty, top_n and include_crosswalk included.

    Same payload and parameters; `run_id` moves from the path to a query parameter so the
    registry-driven report UI can call it like every other report instead of
    special-casing one path shape.
    """
    from .services.uncertainty import propagate
    if run_id is not None:
        run = db.query(CalculationRun).filter(CalculationRun.id == run_id,
                                              CalculationRun.organisation_id == org.id).first()
    else:
        run = db.query(CalculationRun).filter(CalculationRun.organisation_id == org.id)\
            .order_by(CalculationRun.id.desc()).first()
    if run is None:
        raise HTTPException(status_code=404, detail="run not found for this organisation")
    result = propagate(db, run.id, method=method, correlation=correlation,
                       iterations=iterations, confidence=confidence, top_n=top_n,
                       include_crosswalk=include_crosswalk, pool_of=served_pool)
    if not result.get("available") and "run_id" not in result:
        raise HTTPException(status_code=400, detail=result.get("reason", "invalid request"))
    return JSONResponse(result)


@app.get("/reports/assurance_readiness")
def get_assurance_readiness(run_id: Optional[DbInt] = None,
                            org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db)):
    """Assurance readiness of a run, the latest by default. An organisation with no run
    yet is told so in a 200, as by every run-scoped report; another tenant's run is 404."""
    return JSONResponse(_report("assurance_readiness", db, org, run_id=run_id))


@app.post("/targets")
def create_target(name: str = Query(...), target_type: str = Query(...),
                  base_run_id: int = Query(...), base_year: int = Query(...),
                  target_year: int = Query(...), target_reduction_pct: float = Query(...),
                  scope_coverage: str = "1+2", ambition: Optional[str] = None,
                  sbti_validated: bool = False,
                  org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    from .models import EmissionsTarget, CalculationRun
    from .services.calc import _utcnow_iso
    from .services.sbti import VALID_SCOPES
    if target_type not in ("near_term", "long_term", "net_zero"):
        raise HTTPException(status_code=400, detail="target_type must be near_term|long_term|net_zero")
    coverage_tokens = {s.strip() for s in (scope_coverage or "").split("+") if s.strip()}
    if not coverage_tokens or (coverage_tokens - VALID_SCOPES):
        raise HTTPException(status_code=400,
                            detail="scope_coverage must combine scopes 1/2/3 (e.g. '1+2', '1+2+3')")
    if not (0.0 <= target_reduction_pct <= 1.0):
        raise HTTPException(status_code=400, detail="target_reduction_pct must be in [0, 1]")
    from .services.register_numbers import target_years
    target_years(base_year=base_year, target_year=target_year)      # 1990..2100, or 400
    if target_year <= base_year:
        raise HTTPException(status_code=400, detail="target_year must be after base_year")
    from .services.tenant_ids import own_row       # 2**63 is missing too, never a 500
    if own_row(db, org.id, CalculationRun, base_run_id) is None:
        raise HTTPException(status_code=404, detail="base_run_id not found for this organisation")
    t = EmissionsTarget(organisation_id=org.id, name=name, target_type=target_type,
                        scope_coverage=scope_coverage, base_run_id=base_run_id,
                        base_year=base_year, target_year=target_year,
                        target_reduction_pct=target_reduction_pct, ambition=ambition,
                        sbti_validated=sbti_validated, created_at=_utcnow_iso())
    db.add(t); db.commit(); db.refresh(t)
    return {"id": t.id, "name": t.name}


@app.get("/reports/sbti")
def get_sbti_report(target_id: DbInt, current_run_id: Optional[DbInt] = None,
                    current_year: Optional[DbInt] = None,
                    submission_year: Optional[DbInt] = None,
                    org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """`submission_year`: the year the target was or will be submitted for validation,
    from which the near-term timeframe criterion (C13) counts. Not stored; without it
    that criterion is undetermined unless the target year is 2030 (R7). A year before the
    base year, or not before the target year, is refused (400)."""
    return JSONResponse(with_guidance(_report("sbti", db, org, target_id=target_id,
                                              current_run_id=current_run_id,
                                              current_year=current_year,
                                              submission_year=submission_year)))


@app.post("/credits")
def add_credit(registry: str = Query(...), quantity_tco2e: float = Query(...),
               credit_type: str = Query(...), project_id: Optional[str] = None,
               serial_number: Optional[str] = None, vintage_year: Optional[int] = None,
               ccp_approved: bool = False, vcmi_claim: Optional[str] = None,
               org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Register a carbon credit held by the organisation. A registry serial is one credit
    however it is typed (case and surrounding whitespace aside), held once across every
    organisation: a second registration is 409. A credit with no serial is identified by
    the fields it is sent with, so the same one sent twice is 409. `vintage_year` is 1990
    to this year. One entered by mistake is voided (POST /credits/{id}/void)."""
    from .services import carbon_register
    from .services.calc import _utcnow_iso
    from .services.register_numbers import quantity, vintage
    if credit_type not in ("removal", "reduction", "avoidance"):
        raise HTTPException(status_code=400, detail="credit_type must be removal|reduction|avoidance")
    quantity("quantity_tco2e", quantity_tco2e)
    now = _utcnow_iso()
    vintage("vintage_year", vintage_year, int(now[:4]))
    c = carbon_register.add_credit(
        db, org.id, registry=registry, project_id=project_id, serial_number=serial_number,
        vintage_year=vintage_year, quantity_tco2e=quantity_tco2e, credit_type=credit_type,
        ccp_approved=ccp_approved, vcmi_claim=vcmi_claim, now=now)
    return {"id": c.id, "registry": c.registry, "quantity_tco2e": c.quantity_tco2e}


@app.post("/credits/{credit_id}/retire")
def retire_credit(credit_id: int, run_id: int = Query(...),
                  org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Retire a credit against a run, which neutrality then counts. A voided credit is
    never retired (409)."""
    from .services import carbon_register
    from .services.calc import _utcnow_iso
    return carbon_register.retire_credit(db, org.id, credit_id, run_id, _utcnow_iso())


@app.post("/credits/{credit_id}/void", openapi_extra=_documented_body(RegisterVoidBody))
def void_credit(credit_id: int, request: Request,
                principal: "Principal" = Depends(current_principal),
                db: Session = Depends(get_db), raw: bytes = Depends(_request_body)):
    """Void a credit entered by mistake (a typed serial that is not the organisation's, a
    duplicate). JSON body: a REQUIRED non-blank `reason`, kept with who voided it and when.

    The entry stays listed, voided, and the void is final. It counts toward no claim and
    holds no serial, so the credit's true holder can register it. A void does not
    un-retire: a retired credit stays retired, and the run it was applied to moves from
    `applied_to_run_id` to `voided_applied_to_run_id`, so that run's neutrality no longer
    counts it. A voided credit is never retired. Same write gate as every POST, checked
    before the body is read."""
    from .services import carbon_register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "reason")
    body = _narrative_body(request, raw, RegisterVoidBody)
    actor, actor_user_id = actor_fields(principal)
    return carbon_register.void_credit(
        db, principal.org.id, credit_id, reason=body.reason if body is not None else None,
        actor=actor, actor_user_id=actor_user_id, now=_utcnow_iso())


@app.post("/removals/{removal_id}/void", openapi_extra=_documented_body(RegisterVoidBody))
def void_removal(removal_id: int, request: Request, with_reversals: bool = False,
                 principal: "Principal" = Depends(current_principal),
                 db: Session = Depends(get_db), raw: bytes = Depends(_request_body)):
    """Void a removal record entered by mistake. JSON body: a REQUIRED non-blank `reason`,
    kept with who voided it and when.

    The record stays listed, voided, and the void is final; no run counts it from then
    on. Each run that froze it no longer matches the ledger, so its removals statement is
    blocked until it is recomputed: the response names those runs. A removal that a live
    reversal names is 409: `with_reversals=true` voids those of its own period with it, and one
    voided by itself says that it was never lost. Same write gate as every POST, checked before
    the body is read."""
    from .services import carbon_register
    from .services.attribution import actor_fields
    from .services.calc import _utcnow_iso
    _reject_narrative_query_params(request, "reason")
    body = _narrative_body(request, raw, RegisterVoidBody)
    actor, actor_user_id = actor_fields(principal)
    return carbon_register.void_removal(
        db, principal.org.id, removal_id, reason=body.reason if body is not None else None,
        actor=actor, actor_user_id=actor_user_id, now=_utcnow_iso(),
        with_reversals=with_reversals)


@app.get("/reports/neutrality")
def get_neutrality_report(run_id: Optional[DbInt] = None, basis: str = "location",
                          org: Organisation = Depends(current_org),
                          db: Session = Depends(get_db)):
    """ISO 14068-1 neutrality of a run, the latest by default. An organisation with no run
    yet is told so in a 200, as by every run-scoped report; another tenant's run is 404."""
    return JSONResponse(with_guidance(_report("neutrality", db, org, run_id=run_id,
                                              basis=basis)))


@app.get("/reports/issb_s2")
def get_issb_s2_report(run_id: Optional[DbInt] = None,
                       jurisdiction: str = "ISSB",
                       org: Organisation = Depends(current_org),
                       db: Session = Depends(get_db)):
    """IFRS S2 payload; jurisdiction: ISSB | UK_SRS | JP_SSBJ | SG_SGX | HK_HKEX."""
    return JSONResponse(with_guidance(_report("issb_s2", db, org, run_id=run_id,
                                              jurisdiction=jurisdiction)))


@app.get("/reports/csddd")
def get_csddd_report(run_id: Optional[DbInt] = None,
                     target_id: Optional[DbInt] = None,
                     current_year: Optional[DbInt] = None,
                     org: Organisation = Depends(current_org),
                     db: Session = Depends(get_db)):
    """CSDDD Article 22 climate transition-plan CARBON INPUTS readiness map.

    Honest scope: evidences only the GHG inventory (ISSB S2) and a science-based target
    (SBTi) that feed an Art 22 plan — NOT the transition plan, the due-diligence process,
    the human-rights / non-climate impact work, or CSDDD compliance. See report_scope /
    not_produced.
    """
    return JSONResponse(with_guidance(_report(
        "csddd", db, org, run_id=run_id, target_id=target_id, current_year=current_year)))


@app.get("/reports/tcfd")
def get_tcfd_report(run_id: Optional[DbInt] = None,
                    jurisdiction_reference: Optional[str] = None,
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    """TCFD four-pillar cross-reference map over the ISSB S2 output.

    Honest scope: only Metrics & Targets (b) (gross Scope 1/2/3) is produced by the platform,
    sourced from ISSB S2; the other ten recommended disclosures are narrative the preparer
    supplies. Not a complete TCFD report — see the payload's report_scope.
    """
    return JSONResponse(with_guidance(_report(
        "tcfd", db, org, run_id=run_id, jurisdiction_reference=jurisdiction_reference)))


@app.get("/reports/gri")
def get_gri_report(run_id: Optional[DbInt] = None,
                   base_run_id: Optional[DbInt] = None,
                   intensity_denominator: Optional[float] = None,
                   intensity_denominator_unit: Optional[str] = None,
                   intensity_denominator_period_days: Optional[DbInt] = None,
                   org: Organisation = Depends(current_org),
                   db: Session = Depends(get_db)):
    """GRI 305/302 content-index payload (305-5 needs base_run_id).

    `intensity_denominator_period_days` is required alongside a denominator: 305-4/302-3
    divide a period-scoped total by it, so a denominator covering a different span yields
    a ratio wrong by that ratio of spans.
    """
    return JSONResponse(with_guidance(_report(
        "gri", db, org, run_id=run_id, base_run_id=base_run_id,
        intensity_denominator=intensity_denominator,
        intensity_denominator_unit=intensity_denominator_unit,
        intensity_denominator_period_days=intensity_denominator_period_days)))


@app.get("/reports/iso_14064_2")
def get_iso_14064_2_report(request: Request, baseline_run_id: Optional[DbInt] = None,
                           project_run_id: Optional[DbInt] = None,
                           leakage_tco2e: Optional[float] = None,
                           org: Organisation = Depends(current_org),
                           db: Session = Depends(get_db)):
    """ISO 14064-2 project GHG reduction = (baseline run - project run - leakage).

    Honest scope: the quantitative core a validator/verifier would check, not a verified
    assertion. A justified baseline and a quantified leakage are required; the reduction is
    a SEPARATE account from the corporate inventory (do not double-count). See the payload's
    double_counting_warning / requirements_not_produced.

    `baseline_justification` and `project_name` are narrative and have moved to the POST
    form of this same path, which returns an IDENTICAL payload. A GET cannot carry them
    in a body, and leaving them in the query string put a project's name and the prose
    justifying its baseline into the access log verbatim.
    """
    _reject_narrative_query_params(request, *_narrative_keys("iso_14064_2"))
    _refuse_get_body(request, *_narrative_keys("iso_14064_2"))
    return JSONResponse(with_guidance(_report(
        "iso_14064_2", db, org, baseline_run_id=baseline_run_id,
        project_run_id=project_run_id, leakage_tco2e=leakage_tco2e,
        baseline_justification=None, project_name=None)))


@app.post("/reports/iso_14064_2")
def post_iso_14064_2_report(request: Request, baseline_run_id: Optional[int] = None,
                            project_run_id: Optional[int] = None,
                            leakage_tco2e: Optional[float] = None,
                            body: Optional[Iso140642Body] = None,
                            org: Organisation = Depends(current_org),
                            db: Session = Depends(get_db)):
    """The same report as GET /reports/iso_14064_2, with the narrative in the body.

    A POST that reads rather than writes, because the alternative was logging a baseline
    justification in a URL. The payload is byte-for-byte what the GET returns for the
    same inputs — one renderer serves both. So it is open to read-only credentials
    (`_READ_ONLY_POST_ROUTES`), and must never write.

    The guard applies HERE TOO. Sending the narrative in this endpoint's query string
    put it straight back in the access log, and reading only the body meant the report
    was filed with the justification absent and a 200 saying it went fine.
    """
    _reject_narrative_query_params(request, *_narrative_keys("iso_14064_2"))
    return JSONResponse(with_guidance(_report(
        "iso_14064_2", db, org, baseline_run_id=baseline_run_id,
        project_run_id=project_run_id, leakage_tco2e=leakage_tco2e,
        baseline_justification=(body.baseline_justification if body else None),
        project_name=(body.project_name if body else None))))


@app.get("/reports/cdp")
def get_cdp_export(run_id: Optional[DbInt] = None,
                   intensity_denominator: Optional[float] = None,
                   intensity_denominator_unit: Optional[str] = None,
                   intensity_denominator_period_days: Optional[DbInt] = None,
                   verification_status: str = "no_third_party_verification",
                   org: Organisation = Depends(current_org),
                   db: Session = Depends(get_db)):
    """CDP Climate questionnaire export (classic C-codes, labelled)."""
    return JSONResponse(with_guidance(_report(
        "cdp", db, org, run_id=run_id, intensity_denominator=intensity_denominator,
        intensity_denominator_unit=intensity_denominator_unit,
        intensity_denominator_period_days=intensity_denominator_period_days,
        verification_status=verification_status)))


@app.get("/reports/esrs_e1")
def get_esrs_e1_report(run_id: Optional[DbInt] = None,
                       net_revenue_millions: Optional[float] = None,
                       revenue_period_days: Optional[DbInt] = None,
                       revenue_currency: str = "EUR",
                       credits_as_of: Optional[str] = Query(None, description=(
                           "ISO 8601 date or date-time: only credits retired at or before "
                           "this instant are counted in E1-7. No offset means UTC; a date "
                           "alone is midnight UTC at its start, so 2026-12-23 means "
                           "2026-12-23T00:00:00Z and a credit retired later that day is "
                           "not counted. Echoed normalised to UTC. Anything else is a 400.")),
                       comparative_run_id: Optional[DbInt] = None,
                       org: Organisation = Depends(current_org),
                       db: Session = Depends(get_db)):
    """CSRD ESRS E1 quantitative disclosure payload with pre-submission gates.

    credits_as_of (an ISO 8601 instant) freezes the E1-7 credits section for a filing;
    a date alone means midnight UTC at its start, so retirements later that day are
    excluded.

    comparative_run_id names the run holding the PRIOR period's figures (ESRS 1 ¶78).
    The payload's `e1_6_comparative` block is present either way and names the reason
    when a comparative cannot be computed.
    """
    return JSONResponse(with_guidance(_report(
        "esrs_e1", db, org, run_id=run_id, net_revenue_millions=net_revenue_millions,
        revenue_period_days=revenue_period_days, revenue_currency=revenue_currency,
        credits_as_of=credits_as_of, comparative_run_id=comparative_run_id)))


@app.get("/reports/sb253")
def get_sb253_report(request: Request, run_id: Optional[DbInt] = None,
                     assurance_level: str = "none",
                     org: Organisation = Depends(current_org),
                     db: Session = Depends(get_db)):
    """California SB 253 (CCDAA) filing payload with pre-submission gates.

    `assurance_provider` names a firm and has moved to the POST form of this same path,
    which returns an IDENTICAL payload.
    """
    _reject_narrative_query_params(request, *_narrative_keys("sb253"))
    _refuse_get_body(request, *_narrative_keys("sb253"))
    return JSONResponse(with_guidance(_report("sb253", db, org, run_id=run_id,
                                              assurance_level=assurance_level,
                                              assurance_provider=None)))


@app.post("/reports/sb253")
def post_sb253_report(request: Request, run_id: Optional[int] = None,
                      assurance_level: str = "none",
                      body: Optional[Sb253Body] = None,
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """The same report as GET /reports/sb253, with the assuror named in the body.

    Guarded like the GET: a provider sent in this endpoint's query string was logged AND
    dropped from the filing, which is the worse half of the defect, not the better one.
    A POST that reads, so it is open to read-only credentials (`_READ_ONLY_POST_ROUTES`),
    and must never write.
    """
    _reject_narrative_query_params(request, *_narrative_keys("sb253"))
    return JSONResponse(with_guidance(_report(
        "sb253", db, org, run_id=run_id, assurance_level=assurance_level,
        assurance_provider=(body.assurance_provider if body else None))))


def _report_narrative_body(framework_key: str, body) -> dict:
    """The narrative a report's POST form carried, validated against that report's own
    body model, or a 422 naming the key it does not take (never a silent drop)."""
    from pydantic import ValidationError
    from .services.report_narrative import narrative_params
    try:
        return narrative_params(framework_key, body)
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])}
                                      for e in exc.errors(include_url=False)])


def _compliance_checklist(framework_key: str, request: Request, body, org, db):
    from .reports.export import build_report, BUILDERS
    from .reports.compliance import evaluate
    if framework_key not in BUILDERS:
        raise HTTPException(status_code=404, detail=f"unknown report {framework_key!r}")
    params = {k: v for k, v in request.query_params.items()}
    params.update(_report_narrative_body(framework_key, body))
    # The report's own inputs and refusals: a 422, 400 or 404 is the one its route gives.
    payload = build_report(db, org.id, framework_key, params)
    return JSONResponse(evaluate(framework_key, payload))


@app.get("/compliance/{framework_key}")
def get_compliance(framework_key: str, request: Request,
                   org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Required-data checklist for one framework: which mandatory fields this report carries,
    which are missing, and — where the standard sets a number — by how much you fall short.

    Accepts the same query params as the report itself, except its NARRATIVE inputs
    (`services.report_narrative`: the SB 253 assurance provider, the ISO 14064-2 baseline
    justification and project name), which are refused here as on the report's own route.
    POST this path to send them in a JSON body. This is a DATA-completeness check,
    not a compliance opinion: preparer narrative and independent assurance are listed as
    outstanding, never assumed.
    """
    _reject_narrative_query_params(request, *_narrative_keys(framework_key))
    _refuse_get_body(request, *_narrative_keys(framework_key))
    return _compliance_checklist(framework_key, request, None, org, db)


@app.post("/compliance/{framework_key}")
def post_compliance(framework_key: str, request: Request,
                    body: Annotated[_ReportNarrativeJSON, Body()] = None,
                    org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """The same checklist as GET /compliance/{framework_key}, with the report's narrative
    inputs in the JSON body and every other input in the query string, as for the GET.

    A POST that reads, open to read-only credentials (`_READ_ONLY_POST_ROUTES`). A body
    key this report does not take is refused (422), not dropped from the checklist under
    a 200; a narrative key in the URL is refused (400), as on the GET.
    """
    _reject_narrative_query_params(request, *_narrative_keys(framework_key))
    return _compliance_checklist(framework_key, request, body, org, db)


def _export_document(framework_key: str, request: Request, format: str, body, org, db):
    from .reports.export import build_with_compliance, to_csv, to_pdf, BUILDERS
    from .services.calc import _utcnow_iso

    fmt = (format or "csv").lower()
    if fmt not in ("csv", "pdf"):
        raise HTTPException(status_code=400, detail="format must be csv or pdf")
    if framework_key not in BUILDERS:
        raise HTTPException(status_code=404,
                            detail=f"unknown report {framework_key!r}; "
                                   f"one of {sorted(BUILDERS)}")
    params = {k: v for k, v in request.query_params.items() if k != "format"}
    params.update(_report_narrative_body(framework_key, body))
    # The report's own inputs and refusals: a 422, 400 or 404 is the one its route gives.
    payload = build_with_compliance(db, org.id, framework_key, params)

    label = str(payload.get("framework") or framework_key)
    stamp = _utcnow_iso()
    fname = f"{framework_key}_{stamp[:10]}"
    if fmt == "csv":
        return PlainTextResponse(
            to_csv(payload), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{fname}.csv"'})
    try:
        pdf = to_pdf(payload, framework_label=label, organisation=org.name, generated_at=stamp,
                     framework_key=framework_key)
    except ImportError:
        raise HTTPException(status_code=503,
                            detail="PDF export unavailable: reportlab is not installed")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.pdf"'})


@app.get("/export/{framework_key}")
def export_report(framework_key: str, request: Request, format: str = "csv",
                  org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Download any framework report as CSV or PDF.

    The report is REGENERATED server-side from the immutable run using the same renderer as
    the JSON endpoint — an exported document can never contain figures the engine would not
    itself produce. Every query param the JSON endpoint accepts is accepted here too, except
    the report's NARRATIVE inputs (`services.report_narrative`), which are refused in this
    URL: printed into a filed document from a URL, an assurance provider's name had already
    reached the access log. POST this path to send them in a JSON body.

    The PDF is a disclosure DOCUMENT (the framework's fields laid out for a reader), not a
    certification: it carries the same fail-closed verdict, is stamped DRAFT when the report
    is not disclosure-ready, and states that it is unverified.
    """
    _reject_narrative_query_params(request, *_narrative_keys(framework_key))
    _refuse_get_body(request, *_narrative_keys(framework_key))
    return _export_document(framework_key, request, format, None, org, db)


@app.post("/export/{framework_key}")
def post_export_report(framework_key: str, request: Request, format: str = "csv",
                       body: Annotated[_ReportNarrativeJSON, Body()] = None,
                       org: Organisation = Depends(current_org),
                       db: Session = Depends(get_db)):
    """The same document as GET /export/{framework_key}, with the report's narrative inputs
    (an SB 253 assurance provider; an ISO 14064-2 baseline justification and project name)
    in the JSON body, and `format` and every other input in the query string.

    A POST that reads, open to read-only credentials (`_READ_ONLY_POST_ROUTES`). A body
    key this report does not take is refused with 422 rather than dropped from the filing.
    """
    _reject_narrative_query_params(request, *_narrative_keys(framework_key))
    return _export_document(framework_key, request, format, body, org, db)


@app.get("/reports/secr")
def get_secr_report(run_id: Optional[DbInt] = None,
                    intensity_denominator: Optional[float] = None,
                    intensity_denominator_unit: Optional[str] = None,
                    intensity_denominator_period_days: Optional[DbInt] = None,
                    comparative_run_id: Optional[DbInt] = None,
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    """UK SECR disclosure payload with pre-submission validation gates.

    comparative_run_id names the run holding the PRIOR financial year's figures. The
    payload's `prior_year_comparative` block is present either way and names the reason
    when a comparative cannot be computed.
    """
    return JSONResponse(with_guidance(_report(
        "secr", db, org, run_id=run_id,
        intensity_denominator=intensity_denominator,
        intensity_denominator_unit=intensity_denominator_unit,
        intensity_denominator_period_days=intensity_denominator_period_days,
        comparative_run_id=comparative_run_id)))


@app.post("/taxonomy/activities")
def add_taxonomy_activity(name: str = Query(...), reporting_year: int = Query(...),
                          turnover: Optional[float] = None, capex: Optional[float] = None,
                          opex: Optional[float] = None,
                          eligible: bool = False, substantial_contribution: bool = False,
                          dnsh_pass: bool = False, minimum_safeguards_pass: bool = False,
                          objective: Optional[str] = None,
                          org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    """Record an economic activity for the EU Taxonomy KPIs, with its `turnover`, `capex`
    and `opex`. All three are required, 0 where there was none: each KPI is a share of the
    year's total, so an amount left out and stored as 0 raised every other activity's share."""
    from .models import TaxonomyActivity
    from .services.calc import _utcnow_iso
    amounts = (("turnover", turnover), ("capex", capex), ("opex", opex))
    missing = [nm for nm, v in amounts if v is None]
    if missing:
        raise HTTPException(status_code=400, detail=(
            f"missing: {', '.join(missing)}. Send 0 for an amount the activity had none of; "
            f"one left out is unknown, and nothing was stored"))
    for nm, v in amounts:
        if not math.isfinite(v) or v < 0:
            raise HTTPException(status_code=400, detail=f"{nm} must be a finite number >= 0")
    a = TaxonomyActivity(organisation_id=org.id, name=name, reporting_year=reporting_year,
                         turnover=turnover, capex=capex, opex=opex, eligible=eligible,
                         substantial_contribution=substantial_contribution,
                         dnsh_pass=dnsh_pass, minimum_safeguards_pass=minimum_safeguards_pass,
                         objective=objective, created_at=_utcnow_iso())
    db.add(a); db.commit(); db.refresh(a)
    return {"id": a.id, "name": a.name, "reporting_year": a.reporting_year}


@app.get("/reports/eu_taxonomy")
def get_taxonomy_report(reporting_year: DbInt,
                        org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("eu_taxonomy", db, org,
                                              reporting_year=reporting_year)))


@app.get("/reports/ets_mrv")
def get_ets_mrv_report(scheme: str = "EU ETS", run_id: Optional[DbInt] = None,
                       verified: bool = False,
                       org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("ets_mrv", db, org, scheme=scheme,
                                              run_id=run_id, verified=verified)))


@app.get("/reports/esos")
def get_esos_report(run_id: Optional[DbInt] = None,
                    org: Organisation = Depends(current_org), db: Session = Depends(get_db)):
    return JSONResponse(with_guidance(_report("esos", db, org, run_id=run_id)))


@app.get("/frameworks")
def get_frameworks(category: Optional[str] = None):
    """List every framework/standard the platform touches, with support status.
    Public reference data — no authentication."""
    items = list_frameworks()
    if category:
        items = [f for f in items if f["category"].lower() == category.lower()]
    return items


@app.get("/frameworks/{key}")
def get_framework_guidance(key: str):
    """Full guidance for one framework/standard."""
    g = FRAMEWORKS.get(key)
    if g is None:
        raise HTTPException(status_code=404, detail=f"unknown framework {key!r}")
    return {"key": key, **g}


@app.get("/factors")
def list_factors(request: Request, org: Organisation = Depends(current_org),
                 db: Session = Depends(get_db), category: Optional[str] = None,
                 geo: Optional[str] = None, q: Optional[str] = None,
                 limit: Optional[int] = None, offset: Optional[int] = None):
    """The factor catalogue this tenant may see — searchable and paginated.

    Authenticated, and scoped: this was the only route in the application that returned
    rows from a customer-populated table with no credential, which republished both
    operator-licensed catalogues and suppliers' confidential PACT footprints to anonymous
    callers. `factor_visible_to` is the ONE definition of that rule and is applied here.

    SHAPE CHANGE: was a bare JSON array capped at 200 with no search. The mapping
    override dropdown passes no filter, so only the first 200 catalogue rows were ever
    reachable from it and the rest could not be chosen at all. `q` matches category,
    subcategory, source and geography case-insensitively. `category` and `geo` match the
    whole value, without regard to case or surrounding space: `category=Electricity` found
    nothing beside an 'electricity' row, which reads as the catalogue holding none.
    """
    from .services.pagination import next_link_headers, page_block, page_of_query
    limit, offset = _page_args(limit, offset)
    query = db.query(EmissionFactor).filter(factor_visible_to(org.id))
    from sqlalchemy import func as _func, or_ as _or
    for column, asked in ((EmissionFactor.category, category), (EmissionFactor.geography, geo)):
        if asked and asked.strip():
            # The database lowers both sides: SQLite lowers A to Z only, so a value Python
            # had lowered would no longer equal a stored 'Électricité'.
            query = query.filter(
                _func.lower(_func.trim(column)) == _func.lower(asked.strip()))
    if q and q.strip():
        needle = f"%{q.strip().lower()}%"
        query = query.filter(_or(
            _func.lower(EmissionFactor.category).like(needle),
            _func.lower(EmissionFactor.subcategory).like(needle),
            _func.lower(EmissionFactor.source).like(needle),
            _func.lower(EmissionFactor.geography).like(needle)))
    page = page_of_query(query.order_by(EmissionFactor.id), limit, offset)
    # `per_gas` and `gases` are what tell a caller whether `gwp` BINDS. On an
    # aggregate-only factor the vintage is baked into `value`, so a run under a
    # different GWP set will exclude the line; on a per-gas factor the set is applied
    # to the masses at calculation time and `gwp` describes only the (redundant)
    # aggregate. Without this the mapping-override dropdown shows a DEFRA factor as
    # "AR5" whether or not it would actually compute in the reviewer's AR6 run, and a
    # pure F-gas factor looks vintage-locked when it is not.
    body = {"factors": [{"id": f.id, "src": f.source, "ver": f.version,
                         "geo": f.geography, "year": f.year, "cat": f.category,
                         "subcat": f.subcategory, "unit": f.unit, "gwp": f.gwp_set,
                         "value": f.value, "per_gas": f.has_gas_breakdown,
                         "gases": sorted(gas_masses_for_factor(f))}
                        for f in page["rows"]],
            "page": page_block(page, limit, offset)}
    return JSONResponse(body, headers=next_link_headers(request, page))


# =========================================================================================
# DATA LIFECYCLE: read-back, correction, erasure, retention, portability, tenant deletion
# =========================================================================================
# The platform had 125 operations and ZERO DELETE/PUT/PATCH: nothing deleted a tenant or a
# record anywhere, and there was no list endpoint for 20+ object types, so an onboarding
# typo was permanent and invisible and a GDPR Art. 28(3)(g) deletion request could not be
# honoured by API or by DBA.
#
# The deletion POLICY — when a record is hard-deleted, when its personal data is redacted
# instead, and when deletion is refused outright — lives in services/lifecycle.py together
# with the evidence for it. Read that module docstring before changing anything here; the
# short version is that a filed calculation run freezes a figure but not the free text, so
# the text can go while the row stays and the run keeps reproducing byte-identically.
#
# Everything here is organisation-scoped through `current_org`, and the list endpoints get
# their scoping from ONE factory below rather than each handler remembering it.

from .services import finite_values as _finite_values
from .services import lifecycle as _lifecycle
from .services.calc import _utcnow_iso as _lc_now

LIST_PAGE_DEFAULT = 50


def _list_page(db: Session, org: Organisation, model, limit: int, offset: int,
               order_desc: bool = True, derived=None, paginate=None) -> dict:
    """One page of the CALLING org's rows of `model`.

    `derived(row) -> dict`, where given, adds fields the columns alone do not answer,
    computed by the one function that decides them (see `_DERIVED` below).
    `paginate(query, limit, offset)`, where given, is the list's own reading of its page,
    over the rows already held to the organisation: GET /activities narrows them there.

    The organisation filter is applied HERE, not by the caller. The review's worst
    finding class was handlers that resolve the caller's organisation and then never use
    it, so no list endpoint below is given the chance to forget: it names a model and
    gets a scoped page back.

    limit/offset with has_more/next_offset, matching pact_list_footprints — the one good
    pagination example already in the codebase — so every paginated endpoint in the
    platform answers "is there more?" identically. The window is checked by the one gate
    (`_page_args`, 1..1000): a cap of its own made limit=600 a 400 here and a 200 on /runs.
    """
    limit, offset = _page_args(limit, offset)
    q = db.query(model).filter(model.organisation_id == org.id)
    q = q.order_by(model.id.desc() if order_desc else model.id)
    page = (paginate or _lifecycle.paginate)(q, limit, offset)
    cols = model.__table__.columns
    return {
        # A stored infinity or NaN is null with the reason (services/finite_values).
        "items": [{**_finite_values.listed(
                       _lifecycle.safe_row({c.name: getattr(r, c.name) for c in cols})),
                   **(derived(r) if derived is not None else {})}
                  for r in page["rows"]],
        "total_matched": page["total_matched"],
        "limit": limit, "offset": offset,
        "has_more": page["has_more"],
        "next_offset": page["next_offset"] if page["has_more"] else None,
    }


# --- read-back ---------------------------------------------------------------------------
# One GET per tenant-owned object type that had a POST but no way to read it back. Without
# these a preparer could create a record and never see it again, so a typo in an uploaded
# inventory was uncorrectable and invisible. Registered from a table rather than written
# out 19 times, so every one is identically scoped, paginated and credential-filtered.
#
# Each entry is (route path, model, operation id). Models are imported lazily inside the
# factory call so this block stays appendable without touching the import header above.

def _register_list_endpoints():
    from .models import (
        ActivityRecord as _Act, ApiToken as _Tok, AssuranceEngagement as _AsEng,
        CarbonCredit as _Cred, CbamGood as _Cbam, DeliverabilityLink as _Deliv,
        EmissionsTarget as _Tgt, FinancedPosition as _Fin, GranularCertificate as _Gc,
        GranularCertificateWithdrawal as _GcW, HourlyLoad as _Hl, HourlyMeter as _Hm,
        LcaAssessment as _Lca, MarketInstrument as _Mi,
        NatureSite as _NSite, NatureTarget as _NTgt, PactClient as _PClient,
        RemovalRecord as _Rem, ReportingEntity as _Ent, ReportingPeriod as _Per,
        Scope3CategoryDeclaration as _S3Decl, TaxonomyActivity as _Tax, User as _User,
        Crosswalk as _Xw,
    )
    specs = (
        ("/activities", _Act, "list_activities"),
        # Identity. `users` carries no credential; `api_tokens` carries `token_hash`,
        # which `safe_row` strips here by the same name set that protects the
        # organisation key — so neither needs a bespoke serialiser.
        ("/users", _User, "list_users"),
        ("/tokens", _Tok, "list_api_tokens"),
        ("/reporting_periods", _Per, "list_reporting_periods"),
        ("/entities", _Ent, "list_reporting_entities"),
        ("/market_instruments", _Mi, "list_market_instruments"),
        ("/lca/assessments", _Lca, "list_lca_assessments"),
        ("/finance/positions", _Fin, "list_financed_positions"),
        ("/removals", _Rem, "list_removal_records"),
        ("/scope3/declarations", _S3Decl, "list_scope3_declarations"),
        ("/nature/sites", _NSite, "list_nature_sites"),
        ("/nature/targets", _NTgt, "list_nature_targets"),
        ("/assurance/engagements", _AsEng, "list_assurance_engagements"),
        ("/pact/clients", _PClient, "list_pact_clients"),
        ("/hourly/certificates", _Gc, "list_granular_certificates"),
        ("/hourly/certificate_withdrawals", _GcW, "list_granular_certificate_withdrawals"),
        ("/hourly/loads", _Hl, "list_hourly_loads"),
        ("/hourly/meters", _Hm, "list_hourly_meters"),
        ("/hourly/deliverability_links", _Deliv, "list_deliverability_links"),
        ("/targets", _Tgt, "list_emissions_targets"),
        ("/credits", _Cred, "list_carbon_credits"),
        ("/taxonomy/activities", _Tax, "list_taxonomy_activities"),
        ("/cbam/goods", _Cbam, "list_cbam_goods"),
        # The organisation's OWN chart-of-accounts crosswalks; `crosswalks` is mixed
        # tenancy, and the organisation filter leaves the platform's tables out.
        ("/crosswalks/own", _Xw, "list_own_crosswalks"),
    )

    def _assuror_access_of(eng):
        from .services.assurance import assuror_access
        return {"assuror_access": assuror_access(eng)}

    # Rows whose columns are not the whole truth. An engagement's access columns are the
    # grant AS RECORDED: a token expired by conclusion, or revoked, keeps the future
    # `access_token_expires_at` its grant carried. Whether it is live, expired or revoked
    # is decided by `assuror_access`, so the list serves that block beside the columns,
    # the same one the engagement view serves, rather than leave each client to re-derive
    # it from columns that would read as live.
    _DERIVED = {"assurance_engagements": _assuror_access_of}

    def _make(model):
        derived = _DERIVED.get(model.__tablename__)

        def handler(limit: int = Query(LIST_PAGE_DEFAULT), offset: int = Query(0),
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
            return _list_page(db, org, model, limit, offset, derived=derived)
        return handler

    def _activities(limit: int = Query(LIST_PAGE_DEFAULT), offset: int = Query(0),
                    entity_id: Optional[int] = Query(None),
                    to_organisation: Optional[bool] = Query(None),
                    category: Optional[str] = Query(None),
                    source_file: Optional[str] = Query(None),
                    date_from: Optional[str] = Query(None),
                    date_to: Optional[str] = Query(None),
                    mapping_status: Optional[str] = Query(None),
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
        """The organisation's activities, newest first and voided ones included, or those
        every filter given picks: `total_matched` and the pages are of what they pick.

        `entity_id`: attributed to that entity (404 for one that is not this
        organisation's). `to_organisation`: true for those of the organisation itself,
        false for those of any entity. `category` and `source_file`: exactly as stored, a
        category in any case; sent empty, the rows that state none. `mapping_status`:
        unmapped, auto, needs_review, approved or overridden. `date_from` and `date_to`:
        days, YYYY-MM-DD, both inclusive, read as a run reads its reporting period: a row
        with a declared consumption window is listed if any day of it is among them,
        whatever its own date, and a row with no readable date always is. A value that
        cannot be read is refused.

        Paginated with limit/offset; `has_more` and `next_offset` say whether more remain.
        """
        from .services import activity_filters as filters

        def paginate(q, limit, offset):
            q = filters.narrowed(q, org.id, entity_id=entity_id, category=category,
                                 to_organisation=to_organisation, source_file=source_file,
                                 mapping_status=mapping_status)
            return filters.page(q, limit, offset, date_from=date_from, date_to=date_to)
        return _list_page(db, org, _Act, limit, offset, paginate=paginate)

    def _make_admin(model):
        """Same page, but only for a principal who may administer the tenant.

        `current_org` proves only that a credential belongs to the tenant; it applies no
        role or scope check on a GET, by design — reading inventory is what every
        credential is for. The ACCESS-CONTROL STATE is not inventory. Listed through the
        ordinary factory, the weakest credential in the system — the read-only token on
        an `auditor` user, issued precisely so an outside assurance firm need not hold
        the tenant's write key — could enumerate every user's email and role and every
        token's label, scope, expiry and holder.

        The same commit that added these tables already judged that payload too
        sensitive to put in the tenant's OWN export (`lifecycle.EXPORT_EXCLUDED`:
        "an export naming every live credential with its scope and expiry is a map of
        the tenant's attack surface"). Serving it to any credential at all contradicted
        that, so these two read paths take the same gate their writes already take.
        """
        derived = _DERIVED.get(model.__tablename__)

        def handler(limit: int = Query(LIST_PAGE_DEFAULT), offset: int = Query(0),
                    principal: "Principal" = Depends(require_tenant_admin),
                    db: Session = Depends(get_db)):
            return _list_page(db, principal.org, model, limit, offset, derived=derived)
        return handler

    # Tables whose rows describe WHO MAY ACT rather than what was measured. Keyed by
    # TABLE, and the same definition the tenant export withholds from a non-admin
    # (`lifecycle.ADMIN_ONLY_TABLES`): when this was a set of paths here, the export
    # served an auditor's read token exactly what these routes refused it.
    #
    # `pact_clients` is the PACT host's access list: which outside parties may read this
    # tenant's published footprints, whether each grant is still live, and each one's
    # `client_id` — the public half of the credential pair `/auth/token` accepts. It is
    # `/tokens` for partners (label -> partner_name, revoked_at -> revoked), and every
    # route that acts on a row of it (mint, revoke, recipient) is already admin-only.
    _ADMIN_ONLY = _lifecycle.ADMIN_ONLY_TABLES

    for path, model, name in specs:
        app.add_api_route(
            path, _activities if model is _Act else
            (_make_admin if model.__tablename__ in _ADMIN_ONLY else _make)(model),
            methods=["GET"], name=name,
            summary=f"List the calling organisation's {model.__tablename__}",
            description=None if model is _Act else (      # it says what each filter reads
                "Paginated with limit/offset; `has_more` and `next_offset` say whether "
                "more remain. Scoped to the calling organisation. Credential columns "
                "are never returned."),
        )


_register_list_endpoints()


# --- erasure ----------------------------------------------------------------------------

@app.delete("/activities/{activity_id}")
def delete_activity(activity_id: int,
                    mode: str = Query("auto", pattern="^(auto|hard|redact)$"),
                    reason: str = Query("erasure_request"),
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    """Erase one activity. The first DELETE this API has ever had.

    `mode=auto` (default) hard-deletes the row when NO calculation run froze it, and
    redacts its personal free text when one did. `mode=hard` refuses with 409 rather
    than redacting, and the refusal NAMES the runs that block it. `mode=redact` always
    redacts.

    A run whose record of the activities it left out cannot be read may have left this one
    out. Where it could have covered the row it blocks the delete as a run that froze it
    does: it is in `blocking_runs` with `frozen_as` null and the reason in `frozen_as_note`.

    This erases; it does not correct. A redacted row still counts, at the quantity it was
    recorded with, in every later run, `reason=correction` included. To take a wrong row
    out of later runs, void it (POST /activities/{activity_id}/void) and upload the right
    one. A voided row can be erased here as any other.

    Why a frozen activity is redacted rather than deleted: a filed run's figures come
    from the frozen line items, but the SECR/ESOS energy total and the evidence pack's
    transaction detail INNER JOIN the live activities table, so deleting the row makes
    those lines silently vanish from a disclosure that was already filed. Redaction
    clears only `description`, `source_file` and a void's reason — none of which is in
    activities_fingerprint() — so every filed run stays bit-identical. The full argument
    is in services/lifecycle.py.
    """
    if reason not in _lifecycle.REDACTION_REASONS:
        raise HTTPException(
            status_code=400,
            detail="reason must be one of " + ", ".join(_lifecycle.REDACTION_REASONS))
    out = _lifecycle.erase_activity(db, org.id, activity_id,
                                    mode=mode, reason=reason, now=_lc_now())
    if out["action"] == "not_found":
        raise HTTPException(status_code=404,
                            detail="activity not found for this organisation")
    if out["action"] == "blocked":
        # 409, and the body names every blocking run. A bare refusal would leave the
        # caller unable to find out which filed disclosure they would have broken.
        raise HTTPException(status_code=409, detail=out)
    return out


@app.post("/activities/{activity_id}/void", openapi_extra=_documented_body(RegisterVoidBody))
def void_activity(activity_id: int, request: Request,
                  principal: "Principal" = Depends(current_principal),
                  db: Session = Depends(get_db), raw: bytes = Depends(_request_body)):
    """Void an activity entered by mistake (a mistyped quantity, a wrong category, a row
    that is not this organisation's). JSON body: a REQUIRED non-blank `reason`, kept with
    who voided it and when.

    The row stays stored and listed, voided, and the void is final; no run counts it from
    then on. Each run that froze it keeps every figure and no longer matches the current
    data, so it reads as stale until it is computed again: the response names those runs.
    To correct the row, upload the right one: no quantity is edited in place. Same write
    gate as every POST, checked before the body is read."""
    from .services import activity_void
    from .services.attribution import actor_fields
    _reject_narrative_query_params(request, "reason")
    body = _narrative_body(request, raw, RegisterVoidBody)
    actor, actor_user_id = actor_fields(principal)
    return activity_void.void_activity(
        db, principal.org.id, activity_id, reason=body.reason if body is not None else None,
        actor=actor, actor_user_id=actor_user_id)


@app.delete("/hourly/loads")
def delete_hourly_loads_of_meter(metering_point: Optional[str] = Query(None),
                                 reason: str = Query("correction"),
                                 from_hour: Optional[str] = Query(None),
                                 before_hour: Optional[str] = Query(None),
                                 principal: "Principal" = Depends(current_principal),
                                 db: Session = Depends(get_db)):
    """Delete every stored hour of one metering point — or those whose hour starts at or
    after `from_hour` and before `before_hour` (ISO-8601; either may be omitted).

    The correction for an hour withheld because two ids may be one meter ("007" and
    "7", "1001" and "1001.0"; see `ambiguous_load`): delete the wrong id's rows, or,
    for two different meters, re-upload one under a new id and delete its old one.
    `metering_point` is REQUIRED and matched exactly — without it this is a 400, never
    "every meter". Returns how many rows were deleted and their ids. A row whose
    hour_start cannot be read is kept when a range is given and listed in
    `kept_unreadable` (delete it by id). Scoped to the calling organisation, refused to
    a read-only credential, and logged with who did it. Always a hard delete: no
    calculation run freezes hourly load.
    """
    from .services.hourly_time import _parse_hour
    if metering_point is None or not metering_point.strip():
        raise HTTPException(status_code=400,
                            detail="metering_point is required: this deletes one meter's "
                                   "rows and never every meter's")
    if reason not in _lifecycle.REDACTION_REASONS:
        raise HTTPException(
            status_code=400,
            detail="reason must be one of " + ", ".join(_lifecycle.REDACTION_REASONS))
    bounds = {}
    for name, value in (("from_hour", from_hour), ("before_hour", before_hour)):
        if value is not None:
            bounds[name] = _parse_hour(value)
            if bounds[name] is None:
                raise HTTPException(status_code=400,
                                    detail=f"{name} must be an ISO-8601 date-time")
    if (bounds.get("from_hour") and bounds.get("before_hour")
            and bounds["from_hour"] >= bounds["before_hour"]):
        raise HTTPException(status_code=400, detail="from_hour must be before before_hour")
    out = _lifecycle.erase_hourly_loads_of_meter(
        db, principal.org.id, metering_point, reason=reason, actor=principal.actor,
        from_hour=bounds.get("from_hour"), before_hour=bounds.get("before_hour"))
    if out["action"] == "not_found":
        raise HTTPException(status_code=404,
                            detail="no hourly load rows under this metering_point for "
                                   "this organisation")
    return out


@app.delete("/hourly/loads/{load_id}")
def delete_hourly_load(load_id: int, reason: str = Query("correction"),
                       principal: "Principal" = Depends(current_principal),
                       db: Session = Depends(get_db)):
    """Delete one stored hour of load — the correction path for an hour the hourly
    report withholds or cannot place.

    A meter-hour stored more than once is withheld from the hourly Scope 2 report, and a
    row whose hour_start cannot be read keeps its coverage incomplete; no upload may
    overwrite either, because which row a new figure would replace is unknown. An hour
    held under two metering points, one of whose ids may be a rewrite of the other's
    ("1001.0" beside "1001"), is withheld too — DELETE /hourly/loads?metering_point=
    removes a whole id. All are listed by id in the report (`ambiguous_load`,
    `malformed_load`), and this removes the wrong one. Scoped
    to the calling organisation and, like every DELETE, refused to a read-only
    credential; logged with who did it. No calculation run freezes hourly load, so this
    is always a hard delete.
    """
    if reason not in _lifecycle.REDACTION_REASONS:
        raise HTTPException(
            status_code=400,
            detail="reason must be one of " + ", ".join(_lifecycle.REDACTION_REASONS))
    out = _lifecycle.erase_hourly_load(db, principal.org.id, load_id, reason=reason,
                                       actor=principal.actor)
    if out["action"] == "not_found":
        raise HTTPException(status_code=404,
                            detail="hourly load row not found for this organisation")
    return out


# --- retention --------------------------------------------------------------------------

@app.post("/organisations/retention")
def set_retention(retention_days: Optional[int] = Query(None),
                  clear: bool = Query(False),
                  principal: "Principal" = Depends(require_tenant_admin),
                  db: Session = Depends(get_db)):
    """Set (or clear) this organisation's activity retention period, in days.

    NULL means keep indefinitely and is the only default — a processor must not invent a
    retention period on the controller's behalf. Setting it does NOT delete anything:
    there is no scheduler, and retention is applied only when a caller explicitly runs
    POST /retention/apply after inspecting POST /retention/preview.
    """
    org = principal.org
    if clear:
        org.retention_days = None
    else:
        if retention_days is None:
            raise HTTPException(
                status_code=400,
                detail="pass retention_days, or clear=true to keep data indefinitely")
        try:
            org.retention_days = _lifecycle.check_retention_days(retention_days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    db.commit()
    return {"organisation_id": org.id, "retention_days": org.retention_days,
            "note": ("NULL means keep indefinitely. Nothing is deleted until "
                     "POST /retention/apply is called explicitly.")}


@app.post("/retention/preview")
def preview_retention(as_of: Optional[str] = Query(None),
                      retention_days: Optional[int] = Query(None),
                      org: Organisation = Depends(current_org),
                      db: Session = Depends(get_db)):
    """DRY RUN: exactly what applying retention would do, per outcome. Changes nothing.

    Reported as three separate populations rather than one total, because "we would
    touch 400 rows" hides that most of them can only be redacted. Rows with no usable
    date are reported as skipped, never silently deleted — nothing shows them to be
    outside the window, and that is cannot_determine, not yes.
    """
    days = retention_days if retention_days is not None else org.retention_days
    if days is None:
        raise HTTPException(
            status_code=400,
            detail=("no retention period set for this organisation; POST "
                    "/organisations/retention first, or pass retention_days to preview "
                    "a hypothetical one"))
    try:
        return _lifecycle.retention_candidates(db, org.id, days,
                                               as_of or _lc_now()[:10])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/retention/apply")
def apply_retention(confirm: bool = Query(False),
                    as_of: Optional[str] = Query(None),
                    org: Organisation = Depends(current_org),
                    db: Session = Depends(get_db)):
    """Apply this organisation's retention period. Requires confirm=true.

    Hard-deletes only activities no run froze; redacts the rest. Recomputes the candidate
    set rather than trusting a preview the client may have taken minutes ago. A row redacted
    only because a run cannot say whether it left it out is named under
    `unreadable_exclusions`, here and in the preview.
    """
    if org.retention_days is None:
        raise HTTPException(
            status_code=400,
            detail=("no retention period set for this organisation; nothing to apply. "
                    "POST /organisations/retention first."))
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail=("retention deletes data irreversibly — call POST /retention/preview "
                    "first, then repeat this call with confirm=true"))
    today = _lc_now()[:10]
    effective_as_of = as_of or today
    # `as_of` is arithmetically interchangeable with retention_days — the cutoff is
    # as_of minus the period — so a FUTURE as_of turns any retention setting into
    # "delete everything": 100-year retention evaluated as_of 2999 erases the whole
    # inventory. One query parameter must not be able to override the period the
    # organisation deliberately configured.
    #
    # A PAST as_of is safe and left allowed: it moves the cutoff earlier, so it can only
    # select FEWER rows than today would, and it is what makes the tests deterministic.
    # The preview is unbounded on purpose — it changes nothing, and asking "what would
    # age out next year?" is a reasonable question. Apply recomputes its own window
    # regardless, so a future-dated preview cannot be replayed into a deletion.
    if effective_as_of > today:
        raise HTTPException(
            status_code=400,
            detail=(f"as_of {effective_as_of} is in the future, which would widen the "
                    f"retention window past the configured "
                    f"{org.retention_days} days and delete more than this "
                    f"organisation's policy allows; omit it, or pass a date on or "
                    f"before {today}"))
    try:
        return _lifecycle.retention_apply(db, org.id, org.retention_days,
                                          effective_as_of, _lc_now())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# --- portability ------------------------------------------------------------------------

@app.get("/organisations/export")
def export_own_data(principal: "Principal" = Depends(current_principal),
                    db: Session = Depends(get_db)):
    """Everything this organisation owns, as machine-readable JSON.

    The Art. 20 portability answer and the Art. 15 subject-access substrate: a data
    subject's rows are in `activities` and the site/commuting lines referencing them, so
    an Art. 15 request is served by filtering this payload rather than a second
    half-built export path.

    Rows are emitted column-for-column from the table metadata, so the export cannot
    drift as the schema grows. Credential columns are never included, and what is left
    out is stated in the payload rather than left for the reader to notice.

    ANY CREDENTIAL MAY EXPORT, BUT ONLY AN ADMINISTRATOR GETS THE ACCESS-CONTROL STATE.
    `GET /users`, `/tokens`, `/pact/clients` and `/pact/outbox` refuse a principal that
    may not administer. Gated on `current_org`, this route handed that same principal
    every user's email and role, every partner grant and the whole outbox. Those tables
    (`lifecycle.ADMIN_ONLY_TABLES`, the definition the list routes also read) are now
    withheld unless `may_administer`, and each one withheld is named under `excluded`.
    The owner's and an admin's export is unchanged.
    """
    return _lifecycle.export_tenant(db, principal.org.id, _lc_now(),
                                    may_administer=principal.may_administer)


# --- tenant deletion --------------------------------------------------------------------

@app.delete("/organisations/self")
def delete_own_organisation(confirm_org_name: str = Query(...),
                            confirm_irreversible: bool = Query(False),
                            principal: "Principal" = Depends(
                                require_tenant_owner("deleting the organisation")),
                            db: Session = Depends(get_db)):
    """Delete this organisation and EVERYTHING belonging to it. IRREVERSIBLE.

    Two confirmations, matching the existing /organisations/revoke_key precedent: the
    org's own name, and an explicit acknowledgement that this cannot be undone. Both are
    logged with the row counts before deletion.

    Authenticated by the tenant's OWN key rather than the platform admin key on purpose.
    Art. 28(3)(g) is an obligation owed TO the controller, and require_admin returns 503
    when ADMIN_API_KEY is unset (the default) — gating erasure behind it would make the
    customer's own right unexercisable on most deployments.

    FK-safe by construction: the order is derived from the table metadata (children
    first), not hand-maintained. Verified rather than trusted — every org-scoped table is
    re-counted afterwards and `verified_no_orphans` reports the result, so a caller is
    never told "deleted" over rows that survived.

    THE OWNER, NOT MERELY WRITE OR ADMIN. Gated on `current_org` this was reachable by
    any write-scope token, including a `member` one — while the role contract in
    `models.User` reserves tenant deletion to an owner and promises a member only "read
    and write inventory data". A member could not add a user and could delete the
    organisation. Moved to `require_tenant_admin`, it was still reachable by an admin and
    by a user-less admin-scope token; `require_tenant_owner` admits the owner's
    admin-scope token and the organisation key only.
    """
    org = principal.org
    if confirm_org_name != org.name:
        raise HTTPException(status_code=400, detail="confirm_org_name does not match")
    if not confirm_irreversible:
        raise HTTPException(
            status_code=400,
            detail=("this deletes every record belonging to this organisation and cannot "
                    "be undone — GET /organisations/export first if you want a copy, "
                    "then repeat with confirm_irreversible=true"))
    org_id, org_name = org.id, org.name
    out = _lifecycle.delete_tenant(db, org_id, org_name, _lc_now())
    if not out["verified_no_orphans"]:
        # The scan found rows the deletion did not account for. Report it as a server
        # error with the evidence: claiming success here is exactly the fail-open
        # verdict this codebase treats as a defect.
        raise HTTPException(status_code=500, detail={
            "message": ("tenant deletion left rows behind — this is a bug; the "
                        "remaining tables are listed"),
            **out})
    return out


# --- Single-service frontend (optional) ---------------------------------------------------
# When a built frontend exists (frontend/dist, produced by `npm run build`), serve it from
# the SAME origin as the API so one container/host is a complete demo. This mount is added
# LAST, so every API route above matches first; it is the catch-all for the SPA and its
# assets. Guarded by existence, so dev and the test suite (no build present) are unaffected.
# It answers GET and HEAD on no path the API serves (request_boundary.SpaMount).
_frontend_dist = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "frontend", "dist")
if _os.path.isdir(_frontend_dist):
    from fastapi.staticfiles import StaticFiles

    from .services.request_boundary import SpaMount
    app.router.routes.append(SpaMount("/", app=StaticFiles(directory=_frontend_dist, html=True),
                                      name="frontend"))
