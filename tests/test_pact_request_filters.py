"""A RequestCreatedEvent's filters are checked as PACT v3.0.3 types them, before anything
is queued, and a `status` list matches ANY status it names.

Section 5.8.1 types `productId`, `companyId` and `classification` as arrays of URNs,
`geography` as an array of strings, `validOn`, `validAfter` and `validBefore` as date-times,
and `status` as a STRING enum, Active or Deprecated, matched case-insensitively. Section 5.8:
a host "MUST validate the event and return an HTTP 4xx status code if the event is invalid".

`request_filters` passed every value through untyped. `status` [1] raised in `matches`, and
`validOn` 5 or `validAfter` [...] in `_lte`: a plain-text 500, not the Error object. `status`
5 or {"x": 1} was dropped, so the request was answered UNFILTERED. "Foo", or a bare-string
`productId` (read as its characters), was answered NotFound, as if it had been understood.
And a status list was narrowed to its first element, so a footprint whose status was a later
one was left out of an answer that read as complete.
"""
import json
import re

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.models import PactClient, PactOutboundEvent
from app.services import pact_outbound as O
from app.services.pact_host import EVENT_TYPES, validate_event
from tests.pact_outbound_util import env, _bearer, _configure, _rows, _send  # noqa: F401
from tests.test_pact_host import _doc

ACME = "urn:pact:company:customcode:buyer-assigned:acme"   # every _doc's companyIds
ALL = {"d0", "d1", "n"}


@pytest.fixture
def three(env):
    """d0 is superseded by n, so it is served Deprecated; d1 and n are Active. All three
    share one companyId. The client reports a server error as a status, as a partner sees
    it, instead of raising it into the test."""
    assert _configure(env).status_code == 200
    d0, d1 = env["docs"]
    n = _doc(precedingPfIds=[d0["id"]])
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "published"}, json=n)
    assert r.status_code == 200 and r.json()["stored"], r.text
    env["ids"] = {"d0": d0["id"], "d1": d1["id"], "n": n["id"]}
    env["client"] = TestClient(main_mod.app, raise_server_exceptions=False)
    assert _rows(env) == []
    return env


def _ask(env, data, rid):
    """POST a RequestCreatedEvent; (the response, the answer queued for it or None)."""
    r = _send(env, EVENT_TYPES["request_created"], data, event_id=rid)
    rows = [x for x in _rows(env) if x.request_event_id == rid]
    return r, (json.loads(rows[0].payload) if rows else None)


def _served(env, answer) -> dict:
    """{d0|d1|n: status} of the footprints an answer carries; {} for a rejected one."""
    name = {v: k for k, v in env["ids"].items()}
    return {name[p["id"]]: p["status"] for p in answer["data"].get("pfs") or []}


# --- status: one value, or any of several ---------------------------------------------------

@pytest.mark.parametrize("status,expected", [
    (["Active", "Deprecated"], {"d0": "Deprecated", "d1": "Active", "n": "Active"}),
    (["Deprecated", "Active"], {"d0": "Deprecated", "d1": "Active", "n": "Active"}),
    (["deprecated", "ACTIVE"], {"d0": "Deprecated", "d1": "Active", "n": "Active"}),
    # The spec's own form, a string, any case; and the one-element list, as before.
    ("Active", {"d1": "Active", "n": "Active"}),
    (["Active"], {"d1": "Active", "n": "Active"}),
    ("deprecated", {"d0": "Deprecated"}),
    (["Deprecated"], {"d0": "Deprecated"}),
])
def test_a_status_filter_matches_any_status_it_names(three, status, expected):
    r, answer = _ask(three, {"companyId": [ACME], "status": status}, "r-status")
    assert r.status_code == 200, r.text
    assert _served(three, answer) == expected


def test_an_active_footprint_asked_for_as_deprecated_or_active_is_served(three):
    """The reverse order: it was answered NotFound, the request narrowed to Deprecated."""
    pid = three["docs"][1]["productIds"][0]
    r, answer = _ask(three, {"productId": [pid], "status": ["Deprecated", "Active"]}, "r-1")
    assert r.status_code == 200, r.text
    assert answer["type"] == EVENT_TYPES["request_fulfilled"], answer["data"].get("error")
    assert _served(three, answer) == {"d1": "Active"}


def _list(env, params):
    return env["client"].get("/3/footprints", params=params,
                             headers={"Authorization": f"Bearer {_bearer(env)}"})


@pytest.mark.parametrize("params,expected", [
    ([("status", "Active"), ("status", "Deprecated")], ALL),
    ([("status", "Deprecated"), ("status", "active")], ALL),
    ([("status", "Active")], {"d1", "n"}),
    ([("status", "deprecated")], {"d0"}),
    ([("status", "")], ALL),                                   # empty: no filter, as before
])
def test_list_footprints_matches_any_status_a_repeated_key_names(three, params, expected):
    """The same narrowing on the synchronous path: GET /3/footprints read `status` with
    q.get, which keeps the LAST of a repeated key, and dropped the others."""
    r = _list(three, params)
    assert r.status_code == 200, r.text
    name = {v: k for k, v in three["ids"].items()}
    assert {name[d["id"]] for d in r.json()["data"]} == expected


def test_list_footprints_checks_every_status_a_repeated_key_gives(three):
    """Only the last was checked, so an unknown status before a valid one went unread."""
    r = _list(three, [("status", "Foo"), ("status", "Active")])
    assert r.status_code == 400 and r.json()["code"] == "BadRequest", r.text


# --- anything that is not what the spec types it as is a 400 -------------------------------

MALFORMED = [
    ({"status": "Foo"}, "data.status"),
    ({"status": ""}, "data.status"),
    ({"status": 5}, "data.status"),
    ({"status": True}, "data.status"),
    ({"status": {"x": 1}}, "data.status"),
    ({"status": []}, "data.status"),
    ({"status": [1]}, "data.status"),
    ({"status": ["Active", 1]}, "data.status"),
    ({"status": ["Active", "Foo"]}, "data.status"),
    ({"productId": "urn:pact:product:customcode:x:PP-1"}, "data.productId"),
    ({"productId": [1]}, "data.productId"),
    ({"companyId": ACME}, "data.companyId"),
    ({"geography": "DE"}, "data.geography"),
    ({"geography": {"a": 1}}, "data.geography"),
    ({"classification": 5}, "data.classification"),
    ({"validOn": 5}, "data.validOn"),
    ({"validOn": "not a date"}, "data.validOn"),
    ({"validOn": "2026-06-01"}, "data.validOn"),                # a date, not a date-time
    ({"validOn": "2026-02-30T00:00:00Z"}, "data.validOn"),      # no such day
    ({"validOn": "2026-06-01 00:00:00Z"}, "data.validOn"),      # not the T form compared
    ({"validAfter": ["2027-01-01T00:00:00Z"]}, "data.validAfter"),
    ({"validBefore": {"x": 1}}, "data.validBefore"),
    # A zone offset's hours run to 23 and its minutes to 59; it is +hh:mm, with the colon,
    # as the extended format is. A fraction has a digit; nothing follows the zone; and the
    # digits are ASCII, which `_lte` compares as text ('２' sorts after every '0'-'9').
    ({"validOn": "2027-01-01T00:00:00+24:00"}, "data.validOn"),
    ({"validOn": "2027-01-01T00:00:00+02:60"}, "data.validOn"),
    ({"validOn": "2027-01-01T00:00:00+0200"}, "data.validOn"),
    ({"validOn": "2027-01-01T00:00:00.Z"}, "data.validOn"),
    ({"validOn": "2027-01-01T00:00:00Z "}, "data.validOn"),
    ({"validOn": "２０２７-01-01T00:00:00Z"}, "data.validOn"),
    # A time with no zone names no one instant, and RFC 3339 writes an offset +hh:mm.
    ({"validOn": "2027-01-01T00:00:00"}, "data.validOn"),
    ({"validOn": "2027-01-01T00:00:00+02"}, "data.validOn"),
]


@pytest.mark.parametrize("data,field", MALFORMED, ids=[repr(d) for d, _ in MALFORMED])
def test_a_malformed_filter_is_a_400_bad_request_and_nothing_is_queued(three, data, field):
    r, answer = _ask(three, data, "r-bad")
    assert r.status_code == 400, f"{data!r}: HTTP {r.status_code} {r.text[:80]!r}"
    body = r.json()
    assert body["code"] == "BadRequest" and field in body["message"], body
    assert answer is None and _rows(three) == [], "an answer was queued"


# None of these footprints gives a validity period, and each reference period ends at
# 2027-01-01T00:00:00Z, so each is valid from then for 3 years (section 7.3). Which footprints
# the date filters match is pinned on both paths in tests/test_pact_date_filters.py.
WELL_FORMED = [
    ({"validOn": "2028-06-01T00:00:00Z"}, ALL),
    ({"validOn": "2028-06-01t00:00:00.5z"}, ALL),
    # The instant every validity period starts, in lower case (RFC 3339 allows it): valid
    # on it, as start <= validOn <= end. Compared as written, 't' sorted after 'T'.
    ({"validOn": "2027-01-01t00:00:00z"}, ALL),
    ({"validOn": "2027-01-01T02:00:00+02:00"}, ALL),        # that instant, written at +02:00
    ({"validOn": "2027-01-01T23:59:00+23:59"}, ALL),        # the widest offsets there are
    ({"validOn": "2026-12-31T00:01:00-23:59"}, ALL),
    ({"validOn": "2027-01-01T01:59:59+02:00"}, set()),      # a second before it
    ({"validOn": "2026-06-01T00:00:00Z"}, set()),           # applied, not dropped: the
    #                                                         reference period is not valid
    ({"validAfter": "2026-12-31T23:59:59Z", "validBefore": "2030-01-01T00:00:01Z"}, ALL),
    ({"companyId": [ACME], "geography": ["de"],
      "classification": ["urn:pact:classification:cpc:34110"]}, ALL),
    ({"geography": ["FR"]}, set()),
    # Absent and null are no filter; `comment` is free text.
    ({"productId": None, "status": None, "validOn": None, "comment": "for 2026"}, ALL),
    ({}, ALL),
]


@pytest.mark.parametrize("data,expected", WELL_FORMED,
                         ids=[repr(d) for d, _ in WELL_FORMED])
def test_a_well_formed_filter_is_accepted_and_applied(three, data, expected):
    r, answer = _ask(three, data, "r-ok")
    assert r.status_code == 200, r.text
    assert set(_served(three, answer)) == expected
    if not expected:
        assert answer["type"] == EVENT_TYPES["request_rejected"]
        assert answer["data"]["error"]["code"] == "NotFound"


# --- the two layers that refuse it ----------------------------------------------------------

def test_a_malformed_filter_is_refused_before_anything_else_is_looked_at(three):
    """An invalid event is refused as invalid whatever the data owner's state: not answered
    "no events endpoint" for a client without one, and not acknowledged as a resend of a
    request already answered under the same id."""
    other = three["client"].post("/pact/clients", headers=three["hdr"],
                                 json={"partner_name": "Unconfigured"}).json()
    r = _send(three, EVENT_TYPES["request_created"], {"status": 5}, creds=other,
              event_id="r-x")
    assert r.status_code == 400 and "data.status" in r.json()["message"], r.text
    pid = three["docs"][1]["productIds"][0]
    assert _ask(three, {"productId": [pid]}, "r-y")[0].status_code == 200
    r, _ = _ask(three, {"productId": [pid], "status": 5}, "r-y")
    assert r.status_code == 400 and "data.status" in r.json()["message"], r.text
    assert len(_rows(three)) == 1


def test_validate_event_refuses_a_malformed_request_created_event():
    """The envelope check is where a malformed filter is refused: before the client, its
    endpoint or a prior answer are looked at, so the answer to a bad request never depends
    on the data owner's state."""
    ev = {"type": EVENT_TYPES["request_created"], "specversion": "1.0", "id": "x/1",
          "source": "//p", "time": "2027-02-01T10:00:00Z", "data": {"status": 5}}
    v = validate_event(ev)
    assert (v["valid"], v.get("code")) == (False, "BadRequest"), v
    assert "data.status" in v["message"]
    ev["data"] = {"status": "Deprecated"}
    assert validate_event(ev)["valid"] is True


def test_the_service_refuses_unvalidated_filters_and_writes_nothing(three):
    """accept_request_created documents its refusal as {accepted: False, code, message}
    with nothing written, for whatever it is handed."""
    client = three["db"].query(PactClient).one()
    try:
        out = O.accept_request_created(
            three["db"], organisation_id=client.organisation_id,
            client_id=client.client_id,
            event={"id": "x/2", "data": {"validOn": ["2027-01-01T00:00:00Z"]}},
            source="//us/3/events")
    except Exception as exc:                  # what a caller would get instead
        out = {"accepted": None, "raised": repr(exc)}
    assert (out["accepted"], out.get("code")) == (False, "BadRequest"), out
    assert "data.validOn" in out["message"]
    assert _rows(three) == []


# --- a resend is an event like any other ----------------------------------------------------

def _row_state(env) -> dict:
    """Every column of the one outbox row there is."""
    (row,) = _rows(env)
    return {c.name: getattr(row, c.name) for c in PactOutboundEvent.__table__.columns}


def test_a_refused_resend_re_arms_nothing_and_a_corrected_one_re_arms_the_same_answer(three):
    """A request accepted before its filters were checked (a date-only `validOn` was, and
    was compared as text), whose answer died, resent unchanged. It is an invalid event, and
    section 5.8: a host "MUST validate the event and return an HTTP 4xx status code if the
    event is invalid". So it is refused, and its dead answer is left exactly as it was. No
    request data is kept: the row is all the host has of either request, so it cannot tell
    this resend from a new malformed event reusing the id, and to acknowledge one would be
    to acknowledge both. Resent with the bound corrected, under the same id, it re-arms
    that same answer, as any resend does."""
    pid = three["docs"][1]["productIds"][0]
    r, _ = _ask(three, {"productId": [pid], "validOn": "2026-06-01T00:00:00Z"}, "old-1")
    assert r.status_code == 200, r.text
    three["db"].query(PactOutboundEvent).update(
        {PactOutboundEvent.status: "dead",
         PactOutboundEvent.closed_at: "2027-03-01T11:00:00Z"})
    three["db"].commit()
    dead = _row_state(three)

    r, _ = _ask(three, {"productId": [pid], "validOn": "2026-06-01"}, "old-1")
    assert r.status_code == 400, f"HTTP {r.status_code} {r.text[:80]!r}"
    assert r.json()["code"] == "BadRequest" and "data.validOn" in r.json()["message"]
    assert _row_state(three) == dead, "a refused resend changed the answer it repeats"

    r, _ = _ask(three, {"productId": [pid], "validOn": "2026-06-01T00:00:00Z"}, "old-1")
    assert r.status_code == 200, r.text
    again = _row_state(three)
    assert (again["status"], again["closed_at"]) == ("pending", None)
    assert [again[k] for k in ("id", "event_id", "payload")] == \
        [dead[k] for k in ("id", "event_id", "payload")]


def test_the_contract_a_partner_reads_says_a_refused_resend_re_arms_nothing(three):
    """`POST /3/events`'s description is what a partner integrates against, served in the
    OpenAPI document. It promised that resending a request re-arms its dead answer, with no
    word of a resend that a check refuses: one accepted before the check, resent unchanged."""
    r = three["client"].get("/openapi.json")
    assert r.status_code == 200, r.text
    text = " ".join(r.json()["paths"]["/3/events"]["post"]["description"].split())
    resend = text[text.index("Resending the same request"):]
    assert re.match(r".{0,400}?A resend is checked first, like any event: one that fails a "
                    r"check is answered `400` and re-arms nothing", resend), resend[:700]
    assert re.search(r"Resent under the same `id` with the field corrected, it re-arms "
                     r"that same answer", resend), resend[:700]
