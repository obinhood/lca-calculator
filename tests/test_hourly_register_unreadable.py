"""A meter whose rows have an hour that cannot be read is judged against the register too.

A stored load row whose hour_start cannot be read is in no hour, so it could be any
period's: the report already withholds every period's total while one exists, and names it
in `malformed_load`. The meter register did not look at it. A meter that was never
registered, whose only rows were unreadable, left the register reading
`verified_against_register` ("Every meter with load in the period is in the meter
register") when that meter's load may be in the period. And a registered meter whose
only rows were unreadable was said to have "no load data in it at all".

Now the first is listed in `unreadable_load_not_in_register` and the register reads
`register_incomplete`, as for a meter with readable load outside it; the second is still
named as silent (none of its load can be placed), with a sentence saying it holds such
rows. Nothing else moves: a meter with readable load in the period is judged as before,
and the payload's existing keys, `malformed_load` included, keep their shape.
"""
import pytest

from app.models import HourlyLoad, ReportingEntity
from tests.meter_register_util import (
    D1, D2, api, blocks_stating_completeness, csv_upload, register, report, retire,
    rows_for,
)

NOT_VERIFIED, INCOMPLETE, VERIFIED = (
    "not_verified", "register_incomplete", "verified_against_register")
# The note for an incomplete register whose one meter outside it is not registered,
# verbatim: unchanged when no row is unreadable. main also offered "or its active days"
# here; that is the remedy of a meter registered for other dates, which is now named with
# its registration (tests/test_hourly_register_remedies.py), and correcting only the days
# of a registration that does not match the load's point or entity never matches it.
MAIN_INCOMPLETE_NOTE = (
    "1 meter(s) with load in this period are not in the meter register for it (see "
    "with_load_not_in_register). Their load is real and is counted. But a register that "
    "lacks a meter that reported may lack one that did not, so which meters exist is not "
    "verified: register each (POST /hourly/meters); or, where a registration was meant to "
    "match it, correct that registration's metering point or entity as the load stores "
    "them (POST /hourly/meters/{id}/correct).")


@pytest.fixture
def env():
    yield from api()


def _unreadable(env, point, n=1, entity_id=None):
    # n distinct spellings: the database holds one row per meter and hour_start as stored.
    with env["Session"]() as s:
        s.add_all(HourlyLoad(organisation_id=env["org_id"], metering_point=point,
                             entity_id=entity_id, kwh=5.0, grid_region="GB",
                             hour_start=f"2027-01-02T{h % 24:02d}:{h // 24:02d}:00+02:00:00")
                  for h in range(n))
        s.commit()


def _register_block(env, period="d2"):
    body = report(env, env[period])
    return body, body["hour_coverage"], body["hour_coverage"]["meter_register"]


def test_an_unregistered_meter_with_only_unreadable_rows_leaves_the_register_unverified(env):
    csv_upload(env, rows_for("A", D2, 100))
    register(env, "A")
    _unreadable(env, "Z", n=2)
    body, cov, reg = _register_block(env)
    assert reg["status"] == INCOMPLETE
    assert reg["with_load_not_in_register"] == []
    assert reg["unreadable_load_not_in_register_count"] == 1
    assert reg["unreadable_load_not_in_register"] == [
        {"metering_point": "Z", "entity_id": None, "register": "not_registered"}]
    assert reg["note"].startswith(
        "1 meter(s) not in the register for this period have stored load rows whose hour "
        "cannot be read (see unreadable_load_not_in_register): their load may be this "
        "period's. But a register that lacks a meter that reported may lack one")
    assert ("1 meter(s) not in the meter register for this period hold stored load rows "
            "whose hour cannot be read: meter 'Z' (not_registered)") in cov["warning"]
    for where, block in blocks_stating_completeness(body):
        assert block["meter_set"] == INCOMPLETE, where
    # Z is judged, not counted: it has no hour, so it is not a meter of the coverage.
    assert [m["metering_point"] for m in cov["meters"]] == ["A"]
    assert body["emissions"]["hourly_market_based_kg_co2e"] is None    # withheld, as before


def test_a_registered_meter_with_only_unreadable_rows_is_silent_and_says_why(env):
    csv_upload(env, rows_for("A", D2, 100))
    register(env, "A")
    b = register(env, "B")
    _unreadable(env, "B")
    body, cov, reg = _register_block(env)
    assert reg["status"] == VERIFIED                 # B is in the register: nothing outside
    assert reg["unreadable_load_not_in_register"] == []
    assert [m["id"] for m in reg["expected_without_load_data"]] == [b["id"]]
    assert (f"have no load data in it at all: meter 'B' (register id {b['id']}"
            in body["emissions"]["coverage_reason"])
    assert ("1 of them hold stored load rows whose hour cannot be read (see "
            "malformed_load), which may be this period's: for those, no load data means "
            "none whose hour is known.") in body["emissions"]["coverage_reason"]


def test_a_silent_meter_with_no_unreadable_rows_is_worded_as_on_main(env):
    csv_upload(env, rows_for("A", D2, 100))
    register(env, "A")
    register(env, "B")
    _unreadable(env, "Z")                            # someone else's unreadable row
    body, _cov, _reg = _register_block(env)
    assert "hold stored load rows whose hour cannot be read (see malformed_load)" \
        not in body["emissions"]["coverage_reason"]


def test_a_meter_registered_for_other_dates_is_listed_with_its_registration(env):
    csv_upload(env, rows_for("A", D2, 100))
    register(env, "A")
    old = register(env, "R")
    retire(env, old["id"], "2026-12-31")
    _unreadable(env, "R")
    _b, _c, reg = _register_block(env)
    assert reg["status"] == INCOMPLETE
    (u,) = reg["unreadable_load_not_in_register"]
    assert (u["metering_point"], u["register"], u["registered_as"]["id"]) == (
        "R", "registered_for_other_dates", old["id"])


def test_a_meter_with_readable_load_too_is_listed_once_as_before(env):
    csv_upload(env, rows_for("A", D2, 100) + rows_for("C", D2, 10))
    register(env, "A")
    _unreadable(env, "C")
    _b, _c, reg = _register_block(env)
    assert reg["unreadable_load_not_in_register"] == []
    assert [u["metering_point"] for u in reg["with_load_not_in_register"]] == ["C"]
    assert reg["note"] == MAIN_INCOMPLETE_NOTE       # byte-for-byte main's wording


def test_the_meter_is_the_point_and_the_entity(env):
    with env["Session"]() as s:
        e = ReportingEntity(organisation_id=env["org_id"], name="Site",
                            accounting_category="subsidiary")
        s.add(e); s.commit()
        site = e.id
    csv_upload(env, rows_for("A", D2, 100))
    register(env, "A")                               # A with no entity
    _unreadable(env, "A", entity_id=site)            # A of the site: not registered
    _b, _c, reg = _register_block(env)
    assert reg["unreadable_load_not_in_register"] == [
        {"metering_point": "A", "entity_id": site, "register": "not_registered"}]


def test_every_unplaced_meter_is_found_past_one_lookup_chunk(env):
    csv_upload(env, rows_for("A", D2, 100))
    register(env, "A")
    # The rows reach the lookup sorted by meter: Y's 501 fill the first chunk of 500 and
    # spill into the second, and Z's one row is only in the second.
    _unreadable(env, "Y", n=501)
    _unreadable(env, "Z")
    _b, _c, reg = _register_block(env)
    assert [u["metering_point"] for u in reg["unreadable_load_not_in_register"]] == [
        "Y", "Z"]
    assert reg["unreadable_load_not_in_register_count"] == 2


def test_with_no_register_nothing_is_judged(env):
    csv_upload(env, rows_for("A", D1 + D2, 100))
    _unreadable(env, "Z")
    _b, _c, reg = _register_block(env)
    assert (reg["status"], reg["unreadable_load_not_in_register"]) == (NOT_VERIFIED, [])
