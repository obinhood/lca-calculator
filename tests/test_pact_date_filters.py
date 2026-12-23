"""The three PACT date filters compare INSTANTS, as Tech Specs v3.0.3 defines them, on both
paths: `GET /3/footprints` and a RequestCreatedEvent's answer.

Section 5.6.3 (and 5.8.1, in the same words): validOn matches "start validity period <=
validOn <= end validity period", validAfter "a validity period start > validAfter",
validBefore "a validity period end < validBefore", each `string <date-time>`. Section 7.3:
"If no validity period is specified, the ProductFootprint is valid for 3 years starting with
referencePeriodEnd."

`pact_host._lte` compared the first 19 characters of two strings: no zone was read, the
comparison was not strict, and a footprint with no validity period was judged by its
reference period. And `GET /3/footprints` compared whatever it was sent as text, so
`validAfter=0` answered every footprint, where the event path refuses it with 400.
"""
import json

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.services.pact_host import CLOUDEVENTS_MEDIA_TYPE, EVENT_TYPES
from tests.pact_outbound_util import env, _bearer, _configure, _rows, _send  # noqa: F401
from tests.test_pact_host import _doc

# Validity periods, in UTC. The reference period of each ends 2027-01-01T00:00:00Z.
PERIODS = {
    "V": {"validityPeriodStart": "2027-01-01T00:00:00Z",           # 2027-01-01 .. 2028-01-01
          "validityPeriodEnd": "2028-01-01T00:00:00Z"},
    "O": {"validityPeriodStart": "2027-03-01T02:00:00+02:00",      # 2027-03-01 .. 2027-07-01
          "validityPeriodEnd": "2027-06-30T20:00:00-0400"},        # a stored +hhmm is read
    "R": {},                                                       # 2027-01-01 .. 2030-01-01
    "H": {"validityPeriodStart": "2028-01-01T00:00:00Z"},          # 2028-01-01 .. 2030-01-01
    "U": {"validityPeriodStart": "2027-01-01T00:00:00"},           # no zone .. 2030-01-01
    "D": {"validityPeriodStart": "2027-01-01",                     # a date alone, both ends
          "validityPeriodEnd": "2028-01-01"},
}
EVERY = set(PERIODS)


@pytest.fixture
def held(env):
    """The six footprints above, published by the data owner, and a partner with an events
    endpoint, so that both paths can be asked. A server error is a status, not a raise."""
    assert _configure(env).status_code == 200
    env["names"] = {}
    for name, period in PERIODS.items():
        d = _doc(**period)
        r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                               params={"direction": "published"}, json=d)
        assert r.status_code == 200 and r.json()["stored"], r.text
        env["names"][d["id"]] = name
    for d in env["docs"]:                       # the fixture's own two: out of the way
        env["names"][d["id"]] = None
    env["client"] = TestClient(main_mod.app, raise_server_exceptions=False)
    env["seq"] = 0
    return env


def _listed(env, params):
    r = env["client"].get("/3/footprints", params=params,
                          headers={"Authorization": f"Bearer {_bearer(env)}"})
    assert r.status_code == 200, f"{params}: HTTP {r.status_code} {r.text[:120]}"
    return {env["names"][d["id"]] for d in r.json()["data"]} - {None}


def _answered(env, data):
    env["seq"] += 1
    rid = f"dates/{env['seq']}"
    r = _send(env, EVENT_TYPES["request_created"], data, event_id=rid)
    assert r.status_code == 200, f"{data}: HTTP {r.status_code} {r.text[:120]}"
    (row,) = [x for x in _rows(env) if x.request_event_id == rid]
    pfs = json.loads(row.payload)["data"].get("pfs") or []
    return {env["names"][p["id"]] for p in pfs} - {None}


MATCHES = [
    ({}, EVERY),
    # O's validity starts at 2027-03-01T00:00Z, written +02:00. Compared as text it began at
    # 02:00, so 01:00Z was before it; R's period was its reference year, so 2027 missed it.
    ({"validOn": "2027-03-01T01:00:00Z"}, {"V", "O", "R"}),
    # The same instant written two ways is one instant.
    ({"validOn": "2027-03-01T03:00:00+02:00"}, {"V", "O", "R"}),
    # validOn includes the end it names: O's, written -0400 in the document.
    ({"validOn": "2027-07-01T00:00:00Z"}, {"V", "O", "R"}),
    ({"validOn": "2027-07-01T00:00:00.000000001Z"}, {"V", "R"}),    # a nanosecond after it
    ({"validOn": "2029-06-01T00:00:00+02:00"}, {"R", "H"}),
    # The reference period is not the validity period: no footprint is valid in it.
    ({"validOn": "2026-06-01T00:00:00Z"}, set()),
    # Strict: a start AT validAfter is not after it, an end AT validBefore not before it.
    ({"validAfter": "2027-01-01T00:00:00Z"}, {"O", "H"}),
    ({"validAfter": "2027-01-01T01:00:00+02:00"}, {"V", "O", "R", "H"}),   # 2026-12-31 23:00Z
    ({"validAfter": "2026-12-31T23:59:59.999Z"}, {"V", "O", "R", "H"}),
    ({"validBefore": "2028-01-01T00:00:00Z"}, {"O"}),
    # U's end is the default, so validBefore can be answered for it; D's cannot.
    ({"validBefore": "2030-01-01T00:00:00.5Z"}, {"V", "O", "R", "H", "U"}),
    ({"validAfter": "2027-02-01T00:00:00Z", "validBefore": "2029-01-01T00:00:00Z"}, {"O"}),
]


@pytest.mark.parametrize("filters,expected", MATCHES, ids=[repr(f) for f, _ in MATCHES])
def test_both_paths_match_the_footprints_the_specification_names(held, filters, expected):
    assert _listed(held, filters) == expected, "GET /3/footprints"
    assert _answered(held, filters) == expected, "the RequestCreatedEvent's answer"


def test_a_footprint_whose_stored_period_names_no_instant_matches_no_filter_that_needs_it(
        held):
    """U's start has no zone and D's bounds are dates: neither names one instant, so whether
    they are valid then is not known. Not known is not a yes: they match no date filter
    that needs that bound, and are served when none is given."""
    assert {"U", "D"} <= _listed(held, {})
    for filters in ({"validOn": "2027-06-01T00:00:00Z"},
                    {"validAfter": "2020-01-01T00:00:00Z"},
                    {"validOn": "2027-01-01T00:00:00Z"}):          # U's start, read as UTC
        assert _listed(held, filters).isdisjoint({"U", "D"}), filters
        assert _answered(held, filters).isdisjoint({"U", "D"}), filters


# --- GET /3/footprints refuses what the event path refuses ----------------------------------

MALFORMED = ["",                                         # empty: asked for, and names none
             "not a date", "0", "9", "2026-06-01", "2026-06-01 00:00:00Z",
             "2027-01-01T00:00:00",                      # no zone: it names no one instant
             "2027-01-01T00:00:00+0200", "2027-01-01T00:00:00+02",   # not RFC 3339's +hh:mm
             "2026-02-30T00:00:00Z", "2027-01-01T24:00:00Z", "2027-01-01T00:00:60Z",
             "2027-01-01T00:00:00+24:00", "2027-01-01T00:00:00.Z", "2027-01-01T00:00:00Z ",
             "２０２７-01-01T00:00:00Z"]


@pytest.mark.parametrize("key", ["validOn", "validAfter", "validBefore"])
@pytest.mark.parametrize("value", MALFORMED)
def test_list_footprints_refuses_a_malformed_date_filter_with_bad_request(held, key, value):
    r = held["client"].get("/3/footprints", params={key: value},
                           headers={"Authorization": f"Bearer {_bearer(held)}"})
    assert r.status_code == 400, f"{key}={value!r}: HTTP {r.status_code} {r.text[:80]}"
    assert r.json()["code"] == "BadRequest" and key in r.json()["message"], r.json()
    # And the event path refuses it as well, naming the field.
    r = _send(held, EVENT_TYPES["request_created"], {key: value}, event_id="dates/bad")
    assert r.status_code == 400 and f"data.{key}" in r.json()["message"], r.text


@pytest.mark.parametrize("values", [
    ["2028-06-01T00:00:00Z", "garbage"],                 # only the last was read, as text
    ["garbage", "2028-06-01T00:00:00Z"],                 # and the first was never read
    ["2028-06-01T00:00:00Z", "2028-06-01T00:00:00Z"],
    ["", "2028-06-01T00:00:00Z"],                        # an empty value is a value
])
def test_a_date_filter_given_twice_is_refused(held, values):
    r = held["client"].get("/3/footprints", params=[("validOn", v) for v in values],
                           headers={"Authorization": f"Bearer {_bearer(held)}"})
    assert r.status_code == 400 and r.json()["code"] == "BadRequest", r.text
    assert "validOn is one date-time, and it was given 2 times" in r.json()["message"]


@pytest.mark.parametrize("twice", [
    '"validOn": "garbage", "validOn": "2028-06-01T00:00:00Z"',   # only the last was read
    '"validOn": "2028-06-01T00:00:00Z", "validOn": "garbage"',   # and the first never was
    '"validBefore": "2028-06-01T00:00:00Z", "validBefore": "2028-06-01T00:00:00Z"',
    '"productId": ["urn:a"], "productId": ["urn:b"]',
    '"status": "Deprecated", "status": "Active"',
])
def test_a_filter_named_twice_in_an_event_is_refused_as_on_get(held, twice):
    """JSON reads an object that names a member twice as its last value, and never reads
    the first. GET refuses a date filter given twice; a RequestCreatedEvent whose data
    named a filter twice was answered from whichever came last, or refused for it. It is
    refused naming the filter, and nothing is queued. Control: the same event naming it
    once."""
    name, once = twice.split('"')[1], twice.split(", ", 1)[1]

    def post(data, event_id):
        return held["client"].post("/3/events", headers={
            "Authorization": f"Bearer {_bearer(held)}",
            "Content-Type": CLOUDEVENTS_MEDIA_TYPE}, content=(
            '{"type": "%s", "specversion": "1.0", "id": "%s", "source": '
            '"//partner.example/3/events", "time": "2027-02-01T10:00:00Z", "data": {%s}}'
            % (EVENT_TYPES["request_created"], event_id, data)))
    queued = len(_rows(held))
    r = post(twice, "dates/twice")
    assert r.status_code == 400 and r.json() == {
        "code": "BadRequest",
        "message": f"data.{name} is one filter, and it was given 2 times"}, r.text
    assert len(_rows(held)) == queued
    if "garbage" not in once:
        assert post(once, "dates/once").status_code == 200
        assert len(_rows(held)) == queued + 1


@pytest.mark.parametrize("key", ["validOn", "validAfter", "validBefore"])
def test_an_empty_date_filter_is_refused_and_one_left_out_filters_nothing(held, key):
    """Empty is not absent. `?validOn=`, or `?validOn` alone, asks for a date filter and
    names no instant. Read as no filter, it answered every footprint, the widest answer
    there is, to a partner asking for those valid on some date; the event path refuses
    `"validOn": ""` with 400 (MALFORMED above, both paths). Left out, it filters nothing.
    """
    auth = {"Authorization": f"Bearer {_bearer(held)}"}
    for query in (f"{key}=", key):
        r = held["client"].get(f"/3/footprints?{query}", headers=auth)
        assert r.status_code == 400, f"?{query}: HTTP {r.status_code} {r.text[:80]}"
        assert r.json()["code"] == "BadRequest" and key in r.json()["message"], r.json()
    assert _listed(held, {}) == EVERY                             # left out: no filter


def test_a_plus_sent_unencoded_is_told_to_send_it_as_2b_and_the_remedy_is_accepted(held):
    """A query string decodes '+' as a space, so +02:00 sent as written arrives as ' 02:00'.
    The 400 says how to send it, and sent that way it is accepted."""
    auth = {"Authorization": f"Bearer {_bearer(held)}"}
    r = held["client"].get("/3/footprints?validOn=2029-06-01T00:00:00+02:00", headers=auth)
    assert r.status_code == 400 and "%2B" in r.json()["message"], r.text
    r = held["client"].get("/3/footprints?validOn=2029-06-01T00:00:00%2B02:00", headers=auth)
    assert r.status_code == 200, r.text
    assert {held["names"][d["id"]] for d in r.json()["data"]} - {None} == {"R", "H"}


def test_the_contract_states_the_rules(held):
    r = held["client"].get("/openapi.json")
    text = " ".join(r.json()["paths"]["/3/footprints"]["get"]["description"].split())
    for rule in ("start <= validOn <= end, start > validAfter, end < validBefore",
                 "the 3 years from referencePeriodEnd where none is given (section 7.3)",
                 "a `+` sent as `%2B`",
                 "Any other value, an empty one included, or one given twice, is `400` "
                 "`BadRequest`"):
        assert rule in text, rule

