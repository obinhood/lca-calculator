"""The whole API as the audit's fuzzer saw it, for tests/test_request_boundary_*.py.

Every operation the OpenAPI document lists, read with the route that serves it: the
parameters it types, whether it reads a body and how, and which credential it asks for.
A walk over `operations()` is a walk over every route, so a route added tomorrow is asked
the same questions the day it is added (`test_the_document_lists_every_route` holds the
document and the route table to the same set).

`api()` is an organisation on the real app over the engine a test gives it, with each kind
of credential: the owner's key, a read-only token, and the platform admin key. The values
are local test values.
"""
import re
from contextlib import contextmanager
import base64
from dataclasses import dataclass, field

from fastapi import params
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod

ADMIN = "boundary-test-admin-key"
INT4 = (-(2 ** 31), 2 ** 31 - 1)       # PostgreSQL integer: every Integer column
INT8 = (-(2 ** 63), 2 ** 63 - 1)       # bigint: SQL LIMIT and OFFSET, and SQLite INTEGER
WINDOW = {"limit", "offset"}           # what a list route hands to LIMIT and OFFSET

# Ids that services.tenant_ids.own resolves, which answers any value past the column as
# the id that exists nowhere it is: the 404 another tenant's id gets
# (tests/test_tenant_ids_on_writes.py::test_an_id_past_the_widest_key_is_the_same_404).
RESOLVED_AS_MISSING = {("POST", "/calculate/run", "reporting_period_id"),
                       ("POST", "/removals", "reporting_period_id"),
                       ("POST", "/removals", "entity_id"),
                       ("POST", "/removals", "reverses_record_id"),
                       ("POST", "/removals", "stands_for_record_id"),
                       ("POST", "/removals/{removal_id}/void", "removal_id"),
                       ("POST", "/credits/{credit_id}/void", "credit_id"),
                       ("POST", "/activities/{activity_id}/void", "activity_id"),
                       ("POST", "/credits/{credit_id}/retire", "credit_id"),
                       ("POST", "/credits/{credit_id}/retire", "run_id"),
                       ("POST", "/targets", "base_run_id")}

# (method, path, loc) whose route refuses text the database cannot store itself, in its
# own words: the crosswalk routes through the same rule (services.crosswalk_chain
# .unstorable), naming the hop or row that holds it (tests/test_crosswalk_input_boundaries
# .py and tests/test_crosswalk_input_validation.py pin each answer); a PACT recipient's URLs
# as printable ASCII (outbound_http.check_url_shape); and the token endpoint's form, the
# credential itself. Everything else a route takes, the boundary refuses.
CHECKED_BY_THE_ROUTE = {("POST", "/crosswalks", ("query",)),
                        ("GET", "/crosswalks/resolve", ("query",)),
                        ("POST", "/crosswalks/own", ("body",)),
                        ("POST", "/crosswalks/own/{crosswalk_id}/retire", ("body",)),
                        ("POST", "/crosswalks/own/{crosswalk_id}/mappings", ("body",)),
                        ("POST", "/crosswalks/{crosswalk_id}/mappings", ("body",)),
                        ("POST", "/crosswalks/chain", ("body",)),
                        ("POST", "/activities/crosswalk_chain", ("body",)),
                        ("PUT", "/pact/clients/{client_id}/recipient", ("body", "events_url")),
                        ("PUT", "/pact/clients/{client_id}/recipient", ("body", "token_url")),
                        ("POST", "/auth/token", ("body",))}

# (method, path, loc) whose route refuses NUL itself, as one of the control characters its
# rule for the field refuses (hourly_load_store.point_refusal, hourly_meter_corrections
# .valid_reason, hourly_certificate_register.identity_part); a lone surrogate the boundary
# still refuses there.
NUL_CHECKED_BY_THE_ROUTE = {("POST", "/hourly/meters", ("query", "metering_point")),
                            ("POST", "/hourly/certificates", ("query", "issuer")),
                            ("POST", "/hourly/certificates", ("query", "certificate_ref")),
                            ("POST", "/hourly/meters/{meter_id}/correct",
                             ("body", "metering_point")),
                            ("POST", "/hourly/meters/{meter_id}/correct", ("body", "reason")),
                            ("POST", "/hourly/meters/{meter_id}/withdraw", ("body", "reason"))}

# The four report GETs that refuse a body themselves, naming the POST form of the same
# path that takes their narrative (main._refuse_get_body).
REFUSE_THEIR_OWN_BODY = {"/reports/sb253", "/reports/iso_14064_2",
                         "/export/{framework_key}", "/compliance/{framework_key}"}

# Run last: on a tree that does not refuse first, these act, and the rest of a walk would
# be asked of an organisation without its key.
_LAST = ("/organisations/rotate_key", "/organisations/revoke_key")


@dataclass
class Op:
    method: str
    path: str
    doc: dict
    route: APIRoute

    def params(self, location: str, kind: str) -> list:
        """Names of the parameters in `location` whose schema is `kind` ('integer' or
        'string'), as the document types them (Optional is an anyOf with null)."""
        out = []
        for p in self.doc.get("parameters", []):
            s = p.get("schema", {})
            kinds = {s.get("type")} | {a.get("type") for a in s.get("anyOf", [])}
            if p["in"] == location and kind in kinds and s.get("format") != "binary":
                out.append(p["name"])
        return out

    def schema(self, name: str) -> dict:
        return next(p["schema"] for p in self.doc.get("parameters", []) if p["name"] == name)

    def url(self, **path_values) -> str:
        """The path with `path_values` put in, and 1 for every other path parameter."""
        return re.sub(r"\{([^}]+)\}", lambda m: str(path_values.get(m.group(1), 1)), self.path)

    @property
    def raw_body(self) -> bool:
        """Takes its body undecoded, from main._request_body."""
        return main_mod._request_body in set(_calls(self.route.dependant))

    @property
    def json_body(self) -> bool:
        """Reads a JSON body: FastAPI's own, or undecoded and decoded by the handler."""
        content = self.doc.get("requestBody", {}).get("content", {})
        return self.raw_body or "application/json" in content

    @property
    def form_body(self) -> bool:
        """Reads a form or an upload that FastAPI parses itself."""
        f = self.route.body_field
        return f is not None and isinstance(f.field_info, params.Form)

    @property
    def reads_body(self) -> bool:
        calls = set(_calls(self.route.dependant))
        return bool(self.route.body_field) or bool(
            {main_mod._request_body, main_mod._request_form} & calls)

    @property
    def credential(self):
        """'tenant' (X-API-Key), 'admin' (X-Admin-Key), or None: a route that checks its
        caller in its handler, or none at all."""
        headers = {p["name"].lower() for p in self.doc.get("parameters", [])
                   if p["in"] == "header"}
        deps = {getattr(d, "__name__", "") for d in _calls(self.route.dependant)}
        if "require_admin" in deps:
            return "admin"
        if {"current_principal", "current_org"} & deps:
            return "tenant"
        return None if not headers else "handler"

    @property
    def writes(self) -> bool:
        """A write by method, unless it is a POST that only reads."""
        return self.method in ("POST", "PUT", "PATCH", "DELETE") and not (
            self.method == "POST" and self.path in main_mod._READ_ONLY_POST_ROUTES)

    @property
    def pact_host(self) -> bool:
        return self.path.startswith("/3/")


def _calls(dependant):
    for d in dependant.dependencies:
        yield d.call
        yield from _calls(d)


def operations() -> list:
    """Every operation in the OpenAPI document, the ones that act on the caller's key last."""
    spec = main_mod.app.openapi()
    routes = {(m, r.path): r for r in main_mod.app.routes if isinstance(r, APIRoute)
              for m in r.methods}
    ops = [Op(m.upper(), path, doc, routes[(m.upper(), path)])
           for path, docs in spec["paths"].items() for m, doc in docs.items()]
    return sorted(ops, key=lambda o: (o.method == "DELETE" or o.path in _LAST))


def refusal(r) -> tuple:
    """(status, message, field names) of an answer, in this API's envelope or in the PACT
    host's spec-defined {code, message}."""
    try:
        body = r.json()
    except ValueError:
        return r.status_code, r.text[:200], []
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return r.status_code, err.get("message") or "", [
            f.get("name") for f in err.get("fields") or []]
    if isinstance(body, dict) and "code" in body and "message" in body:
        return r.status_code, body["message"], []
    return r.status_code, str(body)[:200], []


def names_input(r, op: Op, name: str) -> bool:
    """The answer is a 4xx refusal that names `name` as the input at fault."""
    status, message, fields = refusal(r)
    if op.pact_host:
        return status == 400 and name in message
    return status == 422 and name in fields


@dataclass
class Env:
    c: TestClient
    owner: dict
    reader: dict
    admin: dict
    Session: object
    made: dict = field(default_factory=dict)

    def every(self, op: "Op" = None) -> dict:
        """Every credential a route may ask for, so a probe reaches what it probes. A route
        that decides its caller first is asked by one it admits, made on first use: the
        owner of engagement 1 (`Op.url` puts 1 in a path), or a PACT partner's token."""
        out = {**self.owner, **self.admin}
        if op is not None and op.path.startswith("/assurance/engagements/{engagement_id}") \
                and "engagement" not in self.made:
            run = self.c.post("/calculate/run", headers=self.owner).json()["run"]["id"]
            self.made["engagement"] = self.c.post("/assurance/engagements", headers=self.owner,
                                                  params={"run_id": run, "standard": "ISAE_3410",
                                                          "level": "limited"}).json()["id"]
            assert self.made["engagement"] == 1, self.made
        if op is not None and op.pact_host:
            if "bearer" not in self.made:
                creds = self.c.post("/pact/clients", headers=self.owner,
                                    json={"partner_name": "Partner"}).json()
                basic = base64.b64encode(f"{creds['client_id']}:{creds['client_secret']}"
                                         .encode()).decode()
                self.made["bearer"] = "Bearer " + self.c.post(
                    "/auth/token", headers={"Authorization": f"Basic {basic}"},
                    data={"grant_type": "client_credentials"}).json()["access_token"]
            out["Authorization"] = self.made["bearer"]
        return out


def pact_partner(env, monkeypatch) -> tuple:
    """A PACT partner of the organisation, with a recipient endpoint and two published
    footprints: (bearer headers for /3/, the first footprint's product id)."""
    from cryptography.fernet import Fernet

    from app.services.secret_box import KEY_ENV_VAR
    from tests.test_pact_host import _doc
    monkeypatch.setenv(KEY_ENV_VAR, Fernet.generate_key().decode())
    docs = [_doc(), _doc()]
    for d in docs:
        r = env.c.post("/pact/footprints/import", headers=env.owner,
                       params={"direction": "published"}, json=d)
        assert r.status_code == 200, r.text[:300]
    creds = env.c.post("/pact/clients", headers=env.owner,
                       json={"partner_name": "Partner"}).json()
    r = env.c.put(f"/pact/clients/{creds['client_id']}/recipient", headers=env.owner, json={
        "events_url": "https://partner.example/3/events",
        "token_url": "https://partner.example/auth/token",
        "recipient_client_id": "us-at-partner", "recipient_client_secret": "s3cret"})
    assert r.status_code == 200, r.text[:300]
    basic = base64.b64encode(f"{creds['client_id']}:{creds['client_secret']}".encode())
    r = env.c.post("/auth/token", headers={"Authorization": f"Basic {basic.decode()}"},
                   data={"grant_type": "client_credentials"})
    assert r.status_code == 200, r.text[:300]
    return {"Authorization": f"Bearer {r.json()['access_token']}"}, docs[0]["productIds"][0]


def request_created(event_id: str, product_id: str) -> dict:
    """A PACT RequestCreatedEvent (section 5.8.1) for one product."""
    from app.services.pact_host import EVENT_TYPES
    return {"type": EVENT_TYPES["request_created"], "specversion": "1.0", "id": event_id,
            "source": "//partner.example/3/events", "time": "2027-02-01T10:00:00Z",
            "data": {"productId": [product_id]}}


@contextmanager
def api(engine, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN)
    monkeypatch.delenv("RATE_LIMIT_PER_MINUTE", raising=False)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app, raise_server_exceptions=False)
        made = c.post("/organisations", params={"name": "Acme"})
        assert made.status_code == 200, made.text
        owner = {"X-API-Key": made.json()["api_key"]}
        minted = c.post("/tokens", headers=owner, params={"scopes": "read"},
                        json={"label": "reader"})
        assert minted.status_code == 200, minted.text
        yield Env(c, owner, {"X-API-Key": minted.json()["api_key"]},
                  {"X-Admin-Key": ADMIN}, Session)
    finally:
        main_mod.app.dependency_overrides.clear()
