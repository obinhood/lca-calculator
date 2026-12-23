"""A partner URL whose host can never be resolved is refused when it is SAVED.

outbound_http's rule 1 promises that a URL the transport cannot put on the wire is refused
at PUT /pact/clients/{client_id}/recipient "rather than retried for two days and
dead-lettered". check_url_shape checked the scheme, the characters, userinfo, query,
fragment and port, but never the host. So `https://partner..example/3/events` (a doubled
dot), a label of 64 characters or a name of 254 were saved with a 200, and every answer and
notice to that partner then sat in retry as a "dns" failure for about 44.6 hours before it
went dead, which the partner's next read revived for another round. getaddrinfo's IDNA step
refuses the first two before any I/O, so no retry could ever have succeeded.
"""
import pytest
from sqlalchemy import update

from app.models import PactRecipientEndpoint
from app.services.outbound_http import (DestinationRefused, ResolutionFailed,
                                        default_resolver)
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, PUBLIC_IP, TOKEN_URL, FakeTransport, env, _configure, _deliver, _queued,
    _rows,
)

NAME_253 = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61])
NAME_254 = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 62])
NOT_DNS = "has a host that is not a valid DNS name"

# Hosts that no resolver could ever be asked for.
NEVER = {
    "an empty label": "partner..example",
    "a leading dot": ".partner.example",
    "a 64-character label": "a" * 64 + ".example",
    "a 254-character name": NAME_254,
    "a comma typed for a dot": "partner,example",
    "a percent escape": "partner%2eexample",
    "a bracketed host that is no IPv6 address": "[v1.partner]",
}
# Hosts that must still be accepted: shape only, they are resolved and vetted at delivery.
STILL_FINE = {
    "an IDNA host in its xn-- form": "xn--prtner-bua.example",
    "a 63-character label": "a" * 63 + ".example",
    "a 253-character name": NAME_253,
    "a trailing dot": "partner.example.",
    "an underscore": "partner_eu.example",
    "an IPv4 literal": PUBLIC_IP,
    "an IPv6 literal with a port": "[2001:db8::1]:8443",
}


def _url(field, host):
    return f"https://{host}/3/events" if field == "events_url" else f"https://{host}/auth/token"


@pytest.mark.parametrize("field", ["events_url", "token_url"])
@pytest.mark.parametrize("why", sorted(NEVER))
def test_a_host_that_can_never_resolve_is_refused_when_saved(env, field, why):
    r = _configure(env, **{field: _url(field, NEVER[why])})
    assert r.status_code == 400, f"{why}: {r.status_code} {r.text}"
    detail = r.json()["detail"]
    assert detail.startswith(f"{field} {NOT_DNS}"), detail
    assert env["db"].query(PactRecipientEndpoint).count() == 0


@pytest.mark.parametrize("field", ["events_url", "token_url"])
@pytest.mark.parametrize("why", sorted(STILL_FINE))
def test_a_host_a_resolver_can_be_asked_for_is_still_accepted(env, field, why):
    url = _url(field, STILL_FINE[why])
    r = _configure(env, **{field: url})
    assert r.status_code == 200, f"{why}: {r.text}"
    assert r.json()[field] == url


def test_a_refused_host_is_named_with_what_is_wrong_with_it(env):
    """The admin is told which rule the host broke, not just that it is wrong."""
    for host, says in (("partner..example", "empty label"),
                       ("a" * 64 + ".example", "longer than 63"),
                       (NAME_254, "longer than 253"),
                       ("partner,example", "letters, digits, hyphens")):
        r = _configure(env, events_url=_url("events_url", host))
        assert r.status_code == 400 and says in r.json()["detail"], r.text


@pytest.mark.parametrize("host", ["partner..example", "a" * 64 + ".example"])
def test_a_host_saved_before_the_check_is_configuration_not_a_dns_retry(env, host):
    """A row saved before this check is not retried for two days: the worker's preflight
    (vet_destination) refuses the URL as configuration, after one attempt that sent
    nothing, and the outbox says why. The token host resolves; the events host goes to
    the REAL resolver, as it would in production."""
    _queued(env)
    env["db"].execute(update(PactRecipientEndpoint).values(
        events_url=_url("events_url", host)))
    env["db"].commit()
    resolved = []

    def resolver(h, port):
        resolved.append(h)
        return [PUBLIC_IP] if h == "partner.example" else default_resolver(h, port)
    t = FakeTransport()
    _deliver(env, t, resolver=resolver)
    (row,) = _rows(env)
    assert (row.status, row.last_error_class) == ("undeliverable", "destination_refused"), \
        (row.status, row.last_error_class, row.last_error)
    assert row.attempt_count == 1 and t.calls == []
    assert NOT_DNS in row.last_error
    assert resolved == ["partner.example"], "the bad host was handed to the resolver"
    view = env["client"].get("/pact/outbox", params={"status": "dead_letter"},
                             headers=env["hdr"]).json()
    assert [i["id"] for i in view["items"]] == [row.id]


@pytest.mark.parametrize("host", ["partner..example", "a" * 64 + ".example"])
def test_a_name_that_cannot_be_encoded_for_dns_is_refused_not_transient(host):
    """The resolver's own answer for such a name, whoever calls it: the IDNA codec refuses
    it before any query is sent, so it is configuration (DestinationRefused), never the
    "did not resolve, try again" of ResolutionFailed."""
    try:
        default_resolver(host, 443)
        caught = None
    except (DestinationRefused, ResolutionFailed) as exc:
        caught = exc
    assert isinstance(caught, DestinationRefused), f"{type(caught).__name__}: {caught}"
    assert "not a valid DNS name" in str(caught)


def test_the_saved_urls_are_unchanged_by_a_refusal(env):
    """A refused PUT stores nothing: the endpoint keeps the URLs it had."""
    assert _configure(env).status_code == 200
    assert _configure(env, token_url=_url("token_url", "partner..example")).status_code \
        == 400
    env["db"].expire_all()
    (ep,) = env["db"].query(PactRecipientEndpoint).all()
    assert (ep.events_url, ep.token_url) == (EVENTS_URL, TOKEN_URL)
