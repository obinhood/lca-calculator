"""A PACT date-time is read by the rule the /3 date filters read it by (pact-numbers-08).

The validator checked a date-time by its first ten characters (`_iso_datetime`), so a date
that does not exist passed: 2027-13-45T00:00:00Z, 2027-02-30T00:00:00Z, 2027-06-01Tnoon.
/pact/validate answered valid and the import stored it, while pact_validity, which reads a
stored bound by the calendar, could not read it: a published footprint the validator passed
was left out of every partner's validOn query, and nothing said so.

Every date-time property is now checked by pact_validity's own grammar and calendar
(`is_date_time`): a real date, alone or with a real time of day, with or without its zone.
One that is no date at all is refused by both routes, naming it, and nothing is stored.
A date alone, or a time with no zone, is still accepted: pact_validity reads such a stored
bound as UNDETERMINED, and test_pact_date_filters (U, D) pins that it is importable. It
names no instant, so in a PUBLISHED footprint whose validity period it decides, the answer
warns that a date filter needing that bound will not match the footprint, and /3 then does
what the warning says. The controls vary only the date-time's text.
"""
import base64

import pytest

from tests.test_demo_seed import _org, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc

# (id, where, property, value, the field the error names). `where` is "pf" for the
# ProductFootprint, "pcf" for its CarbonFootprint, "verification" for pcf.verification.
REFUSED = [
    ("created-month-13", "pf", "created", "2027-13-01T10:00:00Z", "created"),
    ("validityPeriodStart-30-february", "pf", "validityPeriodStart",
     "2027-02-30T00:00:00Z", "validityPeriodStart"),
    ("validityPeriodEnd-month-13-day-45", "pf", "validityPeriodEnd",
     "2027-13-45T00:00:00Z", "validityPeriodEnd"),
    ("validityPeriodEnd-hour-24", "pf", "validityPeriodEnd", "2027-06-01T24:00:00Z",
     "validityPeriodEnd"),
    ("validityPeriodEnd-31-june-alone", "pf", "validityPeriodEnd", "2027-06-31",
     "validityPeriodEnd"),
    ("validityPeriodEnd-prose-after-a-date", "pf", "validityPeriodEnd", "2027-06-01Tnoon",
     "validityPeriodEnd"),
    ("validityPeriodEnd-offset-24", "pf", "validityPeriodEnd", "2028-01-01T00:00:00+24:00",
     "validityPeriodEnd"),
    ("referencePeriodStart-29-february-2025", "pcf", "referencePeriodStart",
     "2025-02-29T00:00:00Z", "pcf.referencePeriodStart"),       # 2025 is a common year
    ("referencePeriodEnd-32-december", "pcf", "referencePeriodEnd", "2026-12-32T00:00:00Z",
     "pcf.referencePeriodEnd"),
    ("completedAt-minute-61", "verification", "completedAt", "2027-01-15T00:61:00Z",
     "pcf.verification.completedAt"),
]

ACCEPTED = [
    ("created-offset", "pf", "created", "2027-02-01T10:00:00+01:00"),
    ("validityPeriodStart-28-february", "pf", "validityPeriodStart", "2027-02-28T00:00:00Z"),
    ("validityPeriodEnd-29-february-2028", "pf", "validityPeriodEnd",
     "2028-02-29T00:00:00Z"),                                    # 2028 is a leap year
    ("validityPeriodEnd-fraction", "pf", "validityPeriodEnd", "2027-06-30T23:59:59.999Z"),
    ("referencePeriodStart-29-february-2024", "pcf", "referencePeriodStart",
     "2024-02-29T00:00:00Z"),
    ("referencePeriodEnd-offset", "pcf", "referencePeriodEnd", "2026-12-31T00:00:00-05:00"),
    ("completedAt-minute-59", "verification", "completedAt", "2027-01-15T00:59:00Z"),
]


def _document(where, prop, value) -> dict:
    d = _doc()
    if where == "pf":
        d[prop] = value
    elif where == "pcf":
        d["pcf"][prop] = value
    else:
        d["pcf"]["verification"] = {"coverage": "PCF program", prop: value}
    return d


def _stored(path, pf_id) -> int:
    return _sql(path, "SELECT COUNT(*) FROM product_footprints WHERE pf_id = ?",
                pf_id)[0][0]


@pytest.mark.parametrize("direction", ["received", "published"])
@pytest.mark.parametrize("where,prop,value,field",
                         [c[1:] for c in REFUSED], ids=[c[0] for c in REFUSED])
def test_a_date_time_that_is_no_date_is_refused_by_both_routes(shared, direction, where,
                                                               prop, value, field):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    doc = _document(where, prop, value)
    verdict = client.post("/pact/validate", headers=hdr, params={"direction": direction},
                          json=doc)
    assert verdict.status_code == 200, verdict.text
    body = verdict.json()
    assert body["valid"] is False, body
    assert field in [e["field"] for e in body["errors"]], body["errors"]
    imported = client.post("/pact/footprints/import", headers=hdr,
                           params={"direction": direction}, json=doc)
    assert imported.status_code == 422, imported.text
    assert imported.json()["errors"] == body["errors"]
    assert _stored(path, doc["id"]) == 0


@pytest.mark.parametrize("where,prop,value",
                         [c[1:] for c in ACCEPTED], ids=[c[0] for c in ACCEPTED])
def test_a_real_date_time_of_the_same_property_is_accepted(shared, where, prop, value):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    doc = _document(where, prop, value)
    verdict = client.post("/pact/validate", headers=hdr, json=doc)
    assert verdict.status_code == 200 and verdict.json()["valid"] is True, verdict.text
    imported = client.post("/pact/footprints/import", headers=hdr, json=doc)
    assert imported.status_code == 200 and imported.json()["stored"] is True, imported.text
    assert _stored(path, doc["id"]) == 1


# --- a bound that names no instant, in a published footprint --------------------------------

# The reference period of `_doc` runs 2026-01-01 .. 2027-01-01 (UTC). Each case writes one
# bound with no zone or no time; its control writes the same bound with its zone. The
# validity period the control states contains 2027-06-01, so validOn then serves it.
VALID_ON = "2027-06-01T00:00:00Z"
UNDETERMINED = [
    # (id, ProductFootprint changes, pcf changes, the field warned, the bounds it decides)
    ("end-a-date-alone", {"validityPeriodStart": "2027-01-01T00:00:00Z",
                          "validityPeriodEnd": "2028-01-01"}, {},
     "validityPeriodEnd", ("end",)),
    ("start-no-zone", {"validityPeriodStart": "2027-01-01T00:00:00",
                       "validityPeriodEnd": "2028-01-01T00:00:00Z"}, {},
     "validityPeriodStart", ("start",)),
    # No validity period: section 7.3's three years from referencePeriodEnd, both bounds.
    ("reference-end-a-date-alone", {}, {"referencePeriodEnd": "2027-01-01"},
     "pcf.referencePeriodEnd", ("start", "end")),
]


def _zoned(value: str) -> str:
    return value + ("Z" if "T" in value else "T00:00:00Z")


def _undetermined_doc(pf: dict, pcf: dict, *, zoned: bool) -> dict:
    d = _doc()
    for k, v in pf.items():
        d[k] = _zoned(v) if zoned and not v.endswith("Z") else v
    for k, v in pcf.items():
        d["pcf"][k] = _zoned(v) if zoned and not v.endswith("Z") else v
    return d


def _partner(client, hdr) -> dict:
    creds = client.post("/pact/clients", headers=hdr, json={"partner_name": "P"}).json()
    basic = base64.b64encode(f"{creds['client_id']}:{creds['client_secret']}".encode())
    tok = client.post("/auth/token", headers={"Authorization": f"Basic {basic.decode()}"},
                      data={"grant_type": "client_credentials"})
    assert tok.status_code == 200, tok.text
    return {"Authorization": f"Bearer {tok.json()['access_token']}"}


def _served_on(client, bearer, pf_id) -> bool:
    listed = client.get("/3/footprints", headers=bearer, params={"validOn": VALID_ON})
    assert listed.status_code == 200, listed.text
    return pf_id in [d["id"] for d in listed.json()["data"]]


def _date_filter_warnings(body) -> list:
    return [w for w in body["warnings"] if "validOn" in w["message"]]


@pytest.mark.parametrize("pf,pcf,field,bounds", [c[1:] for c in UNDETERMINED],
                         ids=[c[0] for c in UNDETERMINED])
def test_a_published_bound_naming_no_instant_is_warned_of_and_served_as_warned(
        shared, pf, pcf, field, bounds):
    client, path = shared
    _, hdr = _org(client, "Publisher")
    bearer = _partner(client, hdr)
    doc = _undetermined_doc(pf, pcf, zoned=False)
    verdict = client.post("/pact/validate", headers=hdr, params={"direction": "published"},
                          json=doc).json()
    assert verdict["valid"] is True, verdict
    imported = client.post("/pact/footprints/import", headers=hdr,
                           params={"direction": "published"}, json=doc)
    assert imported.status_code == 200 and imported.json()["stored"], imported.text
    for body in (verdict, imported.json()):
        warnings = _date_filter_warnings(body)
        assert len(warnings) == 1, body["warnings"]
        warned = warnings[0]
        assert warned["field"] == field, warned
        for bound in bounds:
            assert f"validity period's {' and '.join(bounds)}" in warned["message"], warned
            assert ("validAfter" if bound == "start" else "validBefore") in warned["message"]
    # And /3 does what the warning says: a partner asking for the footprints valid on a
    # date inside the period the document means is not served this one.
    assert _served_on(client, bearer, doc["id"]) is False


@pytest.mark.parametrize("pf,pcf,field,bounds", [c[1:] for c in UNDETERMINED],
                         ids=[c[0] for c in UNDETERMINED])
def test_the_same_bound_written_with_its_zone_is_not_warned_of_and_is_served(
        shared, pf, pcf, field, bounds):
    client, path = shared
    _, hdr = _org(client, "Publisher")
    bearer = _partner(client, hdr)
    doc = _undetermined_doc(pf, pcf, zoned=True)
    imported = client.post("/pact/footprints/import", headers=hdr,
                           params={"direction": "published"}, json=doc)
    assert imported.status_code == 200 and imported.json()["stored"], imported.text
    assert _date_filter_warnings(imported.json()) == []
    assert _served_on(client, bearer, doc["id"]) is True


@pytest.mark.parametrize("pf,pcf,field,bounds", [c[1:] for c in UNDETERMINED],
                         ids=[c[0] for c in UNDETERMINED])
def test_a_received_footprint_is_not_warned_of_a_filter_it_is_never_served_to(
        shared, pf, pcf, field, bounds):
    """Only a published footprint is served on /3, so only one is matched against a date
    filter. Received, the same document carries no such warning."""
    client, _ = shared
    _, hdr = _org(client, "Buyer")
    doc = _undetermined_doc(pf, pcf, zoned=False)
    imported = client.post("/pact/footprints/import", headers=hdr, json=doc)
    assert imported.status_code == 200 and imported.json()["stored"], imported.text
    assert _date_filter_warnings(imported.json()) == []


# --- the reference period's order, compared as instants -------------------------------------

# referencePeriodEnd must be after referencePeriodStart. It was compared as TEXT, so an
# offset reversed the answer. Each case names two instants; its control writes the same two
# instants in UTC, so the cause that varies is how they are written.
ORDER = [
    # (id, start, end, refused?)
    ("end-an-hour-after-written-with-an-offset",       # 2025-12-31T19:00Z .. 20:00Z
     "2026-01-01T00:00:00+05:00", "2025-12-31T20:00:00Z", False),
    ("end-an-hour-after-in-utc", "2025-12-31T19:00:00Z", "2025-12-31T20:00:00Z", False),
    ("end-four-hours-before-written-with-an-offset",   # 2026-01-01T00:00Z .. 2025-12-31T20:00Z
     "2026-01-01T00:00:00Z", "2026-01-01T01:00:00+05:00", True),
    ("end-four-hours-before-in-utc", "2026-01-01T00:00:00Z", "2025-12-31T20:00:00Z", True),
    ("end-at-start-written-two-ways",                  # one instant: not after it
     "2026-01-01T00:00:00Z", "2026-01-01T02:00:00+02:00", True),
]


@pytest.mark.parametrize("start,end,refused", [c[1:] for c in ORDER],
                         ids=[c[0] for c in ORDER])
def test_the_reference_period_is_ordered_by_the_instants_it_names(shared, start, end,
                                                                  refused):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    doc = _doc()
    doc["pcf"].update(referencePeriodStart=start, referencePeriodEnd=end)
    verdict = client.post("/pact/validate", headers=hdr, json=doc).json()
    imported = client.post("/pact/footprints/import", headers=hdr, json=doc)
    if refused:
        assert verdict["valid"] is False and [e["field"] for e in verdict["errors"]] == [
            "pcf.referencePeriodEnd"], verdict
        assert imported.status_code == 422 and _stored(path, doc["id"]) == 0, imported.text
    else:
        assert verdict["valid"] is True, verdict
        assert imported.status_code == 200 and _stored(path, doc["id"]) == 1, imported.text
