"""One HTTP exchange of a PACT delivery attempt, and how its answer is classed.

pact_delivery runs the attempt: it reads the endpoint, takes the token from its cache or
fetches one, sends the event and records what happened. This module holds the exchanges
themselves — the preflight that vets a URL, the POST, the token request — and the words a
stop is recorded with. Every stop is a `_Stop` carrying the stage, the outcome (retry,
permanent or configuration), the error class and the detail; pact_delivery's module
docstring is the table of what each outcome does to the row.
"""
from typing import Optional

from .outbound_http import (DestinationRefused, ResolutionFailed, TransportError,
                            media_type, redirect_target, vet_destination)
from .pact_tokens import TokenResponseUnusable, basic_credentials, read_token_response

# What a token-stage reason says of the event. The token is fetched before the event is
# sent — except the fresh one asked for after the events endpoint's 401 (`_attempt`).
NOT_SENT, NOT_SENT_AGAIN = "so the event was not sent", "so the event was not sent again"
AFTER_401 = "events endpoint answered 401, so a fresh token was requested: "
# What releases a row whose fix is the PARTNER's, which this database cannot see.
ONCE_IT_DOES = ("once it does, or token_url is corrected, re-save the endpoint (PUT "
                "/pact/clients/{client_id}/recipient) and requeue the row (POST "
                "/pact/outbox/{id}/requeue); a notice is also revived by the partner's "
                "next read after the re-save")


def classify_status(code: Optional[int]) -> str:
    """'delivered' | 'retry' | 'permanent' | 'configuration'. See pact_delivery's module
    docstring."""
    if not isinstance(code, int):
        return "retry"
    if 200 <= code <= 299:
        return "delivered"
    if code in (408, 429) or 500 <= code <= 599:
        return "retry"
    if 400 <= code <= 499:
        return "permanent"
    if 300 <= code <= 399:
        return "configuration"           # a redirect: the configured URL needs fixing
    return "retry"


class _Stop(Exception):
    """An attempt ended before delivery. Carries what to record."""

    def __init__(self, stage: str, outcome: str, error_class: str, detail: str,
                 status_code: Optional[int] = None):
        super().__init__(detail)
        self.stage, self.outcome, self.error_class = stage, outcome, error_class
        self.detail, self.status_code = detail, status_code


def _http_stop(stage: str, resp, request_url: str, unsent: str = NOT_SENT) -> _Stop:
    code = resp.status
    if stage == "token" and isinstance(code, int) and 400 <= code <= 499 \
            and classify_status(code) == "permanent":
        # Not the event: a token is per recipient, not per event.
        if code in (400, 401):
            return _Stop(stage, "configuration", "credentials_rejected",
                         f"token endpoint answered {code}: it refuses the client "
                         f"credentials configured for it, {unsent}: correct "
                         f"recipient_client_id and recipient_client_secret, or token_url "
                         f"(PUT /pact/clients/{{client_id}}/recipient)", code)
        fix = ("the partner must allow this client (or the address it calls from); "
               f"{ONCE_IT_DOES}" if code == 403 else    # seldom a wrong URL: a refusal
               "correct this partner's token_url (PUT /pact/clients/{client_id}/recipient)")
        return _Stop(stage, "configuration", "token_endpoint_refused",
                     f"token endpoint answered {code}, {unsent}: {fix}", code)
    outcome = classify_status(code)
    if isinstance(code, int) and 300 <= code <= 399:   # a non-int is a retry, not a crash
        field = "token_url" if stage == "token" else "events_url"
        where = redirect_target(getattr(resp, "location", None), request_url)
        return _Stop(stage, outcome, "redirect_not_followed",
                     f"{stage} endpoint answered {code} {where}; redirects are never "
                     f"followed: correct this partner's {field} "
                     f"(PUT /pact/clients/{{client_id}}/recipient)", code)
    return _Stop(stage, outcome, "http_status", f"{stage} endpoint answered {code}", code)


def _post(transport, stage: str, dest, headers: dict, body: bytes):
    try:
        return transport.post(dest.url, headers=headers, body=body, connect_ip=dest.ip)
    except TransportError as exc:
        raise _Stop(stage, "retry", exc.error_class,
                    f"{stage} request failed: {exc.error_class}") from None
    except DestinationRefused:
        raise _Stop(stage, "configuration", "destination_refused",
                    f"{stage} destination refused by the transport") from None
    except Exception as exc:                       # a transport bug must not kill the run
        # The exception's TYPE only: its message could quote a header it was handed.
        raise _Stop(stage, "retry", "transport_error",
                    f"{stage} request raised {type(exc).__name__}") from None


def _vet(stage: str, url: str, resolver):
    try:
        return vet_destination(url, resolver)
    except DestinationRefused as exc:
        raise _Stop("preflight", "configuration", "destination_refused",
                    f"{stage} URL refused: {exc}") from None
    except ResolutionFailed as exc:
        raise _Stop("preflight", "retry", "dns", f"{stage} URL: {exc}") from None


def _fetch_token(transport, dest, recipient_client_id: str, secret: str,
                 unsent: str = NOT_SENT) -> tuple:
    """(access_token, expires_in or None), or _Stop. `unsent` is what a refusal says of
    the event: NOT_SENT_AGAIN when it has been sent once already (`_attempt`)."""
    resp = _post(transport, "token", dest,
                 {"Authorization": basic_credentials(recipient_client_id, secret),
                  "Content-Type": "application/x-www-form-urlencoded",
                  "Accept": "application/json"},
                 b"grant_type=client_credentials")
    if classify_status(resp.status) != "delivered":
        raise _http_stop("token", resp, dest.url, unsent)
    if getattr(resp, "body_error", None):
        raise _Stop("token", "retry", "token_response_incomplete",
                    f"token endpoint answered {resp.status} but its body failed "
                    f"({resp.body_error})", resp.status)
    try:
        return read_token_response(resp)
    except TokenResponseUnusable as bad:       # the body and any token stay unrecorded
        size = f"{'more than ' if resp.truncated else ''}{len(resp.body)} bytes"
        ctype = media_type(getattr(resp, "content_type", None))
        fix = ((f"it issued a token that cannot be sent, {unsent}: the partner's token "
                "endpoint must issue visible-ASCII tokens (RFC 6750 section 2.1); "
                f"{ONCE_IT_DOES}")
               if bad.unsendable else
               (f"it issued no bearer token, {unsent}: correct this partner's token_url "
                "(PUT /pact/clients/{client_id}/recipient)"))
        raise _Stop("token", "configuration", "token_response_invalid",
                    f"token endpoint answered {resp.status} with {ctype} and {size}, "
                    f"{bad.missing}; {fix}", resp.status) from None
