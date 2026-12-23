"""An hourly report that is not available still accounts for every certificate held.

#131 made the available report account for every certificate once. Its early returns
did not: when the period is not found, has no usable dates, has no hourly load, has only
load rows whose hour cannot be read, or has every loaded hour withheld as ambiguous, the
report answered `available: False` with no certificate in it at all.

Reproduced on main (b502686) through the endpoint, on a fresh SQLite database: two
certificates registered for the period, E/REF-ALPHA (300 kWh, hour 03) and E/REF-BRAVO
(200 kWh, hour 14). For each of the five reasons, neither ref appears anywhere in the
payload, and 300, 200 and 500 are not a numeric leaf of it. A tenant whose meter data
failed to load saw a report that said nothing about the 500 kWh it holds.

Now every unavailable payload carries a `certificates` block. With a period window, each
certificate placed in it is in #131's `in_hours_with_no_scored_load` (every hour of the
period has no load scored); with no window (period not found, or undated) whether a
certificate falls in the period cannot be determined, so it is counted under
`period_cannot_be_scoped`, never as outside. Either way the block says in plain words
that none can be matched because there is no load to match against, and #131's
`reconcile` checks it against the stored certificates at publication precision; a
breakdown that does not add up is not shown.

Imports of new names are inside the tests that need them, so that on main each test
FAILS rather than the file failing to collect.
"""
import math

import pytest

from app.models import GranularCertificate, HourlyLoad, Organisation, ReportingPeriod
from app.services.hourly_scope2 import match
from tests.green_button_util import api_env

H = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]
NO_DATA = "no meter has load data in this hour"
AMBIGUOUS = "this hour's load is withheld as ambiguous (see hour_coverage.ambiguous_load)"
IN_HOURS = "certificates.in_hours_with_no_scored_load.kwh"
HALF = 0.5e-6


# --- fixtures --------------------------------------------------------------------------

@pytest.fixture
def env():
    yield from api_env()


def _in_api_db(fn):
    """Run fn(session, org_id) against the API's database and commit."""
    from app import main as main_mod
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    try:
        out = fn(s, s.query(Organisation).one().id)
        s.commit()
        return out
    finally:
        s.close()


def _register_two(client, hdr):
    for ref, hour, kwh in (("REF-ALPHA", 3, 300.0), ("REF-BRAVO", 14, 200.0)):
        r = client.post("/hourly/certificates", headers=hdr, params={
            "issuer": "E", "certificate_ref": ref, "production_start": H[hour],
            "production_end": H[hour + 1], "kwh": kwh, "grid_region": "GB"})
        assert r.status_code == 200, r.text


def _undated(s, org_id):
    p = ReportingPeriod(organisation_id=org_id, label="undated")
    s.add(p); s.flush()
    return p.id


def _unreadable(s, org_id):
    s.add(HourlyLoad(organisation_id=org_id, metering_point="m", hour_start="not-a-date",
                     kwh=50.0, grid_region="GB"))


def _ambiguous_03(s, org_id):
    """Meter m's hour 03 stored twice: every loaded hour is withheld as ambiguous."""
    s.add_all([HourlyLoad(organisation_id=org_id, metering_point="m", hour_start=stored,
                          kwh=100.0, grid_region="GB") for stored in (H[3], H[3] + "Z")])


def _scenario(client, hdr, period, reason):
    """Set up one unavailable reason; return the period id to ask for."""
    if reason == "not_found":
        return 999999
    if reason == "no_dates":
        return _in_api_db(_undated)
    if reason == "unreadable":
        _in_api_db(_unreadable)
    if reason == "ambiguous":
        _in_api_db(_ambiguous_03)
    return period


def _report(client, hdr, period):
    r = client.get("/reports/hourly_scope2", headers=hdr,
                   params={"reporting_period_id": period})
    assert r.status_code == 200, r.text
    return r.json()


def _org_period(db, name="Certificates", **dates):
    org = Organisation(name=name)
    db.add(org); db.commit(); db.refresh(org)
    p = ReportingPeriod(organisation_id=org.id, label="D1", **dates)
    db.add(p); db.commit(); db.refresh(p)
    return org, p


def _cert(org_id, ref, start, end, kwh, **kw):
    return GranularCertificate(
        organisation_id=org_id, issuer="E", certificate_ref=ref, production_start=start,
        production_end=end, kwh=kwh, technology="wind", grid_region="GB",
        kg_co2e_per_kwh=0.0, **kw)


WINDOW = ("no_load", "unreadable", "ambiguous")
NO_WINDOW = ("not_found", "no_dates")


# --- each unavailable reason lists and reconciles every certificate ----------------------

@pytest.mark.parametrize("reason", WINDOW)
def test_an_unavailable_period_lists_every_certificate_in_hours_with_no_scored_load(
        env, reason):
    """The reproduction, through the endpoint. Main listed neither certificate."""
    client, hdr, period, _ = env
    _register_two(client, hdr)
    body = _report(client, hdr, _scenario(client, hdr, period, reason))
    assert body["available"] is False

    c = body["certificates"]
    block = c["in_hours_with_no_scored_load"]
    first = AMBIGUOUS if reason == "ambiguous" else NO_DATA
    assert {k: block[k] for k in (
        "covers", "kwh", "certificates", "hours", "hours_without_load_data",
        "hours_withheld_as_ambiguous", "would_have_matched", "certificate_refs")} == {
        "covers": "hours_with_no_scored_load", "kwh": 500.0, "certificates": 2,
        "hours": 2, "hours_without_load_data": 1 if reason == "ambiguous" else 2,
        "hours_withheld_as_ambiguous": 1 if reason == "ambiguous" else 0,
        "would_have_matched": "cannot_determine",
        "certificate_refs": ["E/REF-ALPHA", "E/REF-BRAVO"]}
    assert block["hours_listed"] == [
        {"hour": H[3], "kwh": 300.0, "certificates": 1, "grid_regions": ["GB"],
         "why": first},
        {"hour": H[14], "kwh": 200.0, "certificates": 1, "grid_regions": ["GB"],
         "why": NO_DATA}]
    assert c["excluded"] == {"retired_for_another_period": 0, "unparseable_window": 0,
                             "outside_period": 0}
    # Both are issued per hour, so none is apportioned; and nothing was matched, so
    # no matched figure is published, not even a zero.
    a = c["apportioned"]
    assert {k: a[k] for k in a if k not in ("rule", "note")} == {
        "certificates": 0, "kwh_in_period": 0.0, "matched_kwh": None,
        "with_apportioned_matching": None, "without_apportioned_matching": None, "listed": []}

    rec = c["reconciliation"]
    assert (rec["covers"], rec["reconciles"], rec["certificates_held"],
            rec["certificates_held_kwh"], rec["sum_of_terms_kwh"],
            rec["difference_kwh"]) == (
        "every_certificate_the_organisation_holds", True, 2, 500.0, 500.0, 0.0)
    assert rec["terms"] == [
        {"term": "in_hours_with_no_scored_load", "kwh": 500.0, "published_as": IN_HOURS},
        {"term": "retired_for_another_period", "kwh": 0.0, "certificates": 0},
        {"term": "unparseable_window", "kwh": 0.0, "certificates": 0},
        {"term": "outside_period", "kwh": 0.0, "certificates": 0},
        {"term": "outside_period_part_of_certificates_straddling_its_edge",
         "kwh": 0.0, "certificates": 0}]
    assert rec["certificate_count"] == {
        "held": 2, "retired_for_another_period": 0, "unparseable_window": 0,
        "outside_period": 0, "placed_in_the_period": 2}
    # #131's tolerance, from publication precision: 5 terms, 6 half-units.
    assert rec["tolerance_kwh"] == 6 * (HALF + math.ulp(500.0))


@pytest.mark.parametrize("reason", NO_WINDOW)
def test_a_period_with_no_hours_lists_every_certificate_as_unplaceable(env, reason):
    """No period window to place a certificate in: whether each falls in the period
    cannot be determined, so none is counted as in it and none as outside it."""
    client, hdr, period, _ = env
    _register_two(client, hdr)
    body = _report(client, hdr, _scenario(client, hdr, period, reason))
    assert body["available"] is False

    c = body["certificates"]
    assert "in_hours_with_no_scored_load" not in c
    block = c["period_cannot_be_scoped"]
    assert (block["kwh"], block["certificates"], block["certificate_refs"]) == (
        500.0, 2, ["E/REF-ALPHA", "E/REF-BRAVO"])
    assert ("not found" if reason == "not_found" else "no usable start/end date") in (
        block["why"])
    assert "none is counted as in the period and none as outside it" in block["note"]
    assert c["excluded"] == {"retired_for_another_period": 0, "unparseable_window": 0,
                             "period_cannot_be_scoped": 2}
    # No hour to spread a window over: whether any is apportioned is unknown, not 0.
    a = c["apportioned"]
    assert {k: a[k] for k in a if k not in ("rule", "note")} == {
        "certificates": None, "kwh_in_period": None, "matched_kwh": None,
        "with_apportioned_matching": None, "without_apportioned_matching": None, "listed": None}
    assert "cannot be determined" in a["note"]

    rec = c["reconciliation"]
    assert (rec["reconciles"], rec["certificates_held"], rec["certificates_held_kwh"],
            rec["sum_of_terms_kwh"]) == (True, 2, 500.0, 500.0)
    assert rec["terms"] == [
        {"term": "retired_for_another_period", "kwh": 0.0, "certificates": 0},
        {"term": "unparseable_window", "kwh": 0.0, "certificates": 0},
        {"term": "period_cannot_be_scoped", "kwh": 500.0, "certificates": 2}]
    # Not "outside_period: 0": that would say none is outside, which is unknown.
    assert rec["certificate_count"] == {
        "held": 2, "retired_for_another_period": 0, "unparseable_window": 0,
        "period_cannot_be_scoped": 2}
    assert rec["tolerance_kwh"] == 4 * (HALF + math.ulp(500.0))


@pytest.mark.parametrize("reason", WINDOW + NO_WINDOW)
def test_an_organisation_with_no_certificates_reconciles_to_zero(env, reason):
    client, hdr, period, _ = env
    rec = _report(client, hdr, _scenario(client, hdr, period, reason))[
        "certificates"]["reconciliation"]
    assert (rec["reconciles"], rec["certificates_held"], rec["certificates_held_kwh"],
            rec["sum_of_terms_kwh"]) == (True, 0, 0.0, 0.0)


# --- the "cannot match" wording ----------------------------------------------------------

@pytest.mark.parametrize("reason", WINDOW + NO_WINDOW)
def test_it_says_none_can_be_matched_because_there_is_no_load(env, reason):
    client, hdr, period, _ = env
    _register_two(client, hdr)
    c = _report(client, hdr, _scenario(client, hdr, period, reason))["certificates"]
    said = c["cannot_match"]
    assert said.startswith("None of these certificates can be matched, because there is "
                           "no load to match against")
    assert "Nothing is matched, nothing is surplus and nothing is rejected" in said
    assert "nothing is reduced: no CFE score and no emissions figure is computed" in said
    rec_note = c["reconciliation"]["note"]
    assert "There is no matched, surplus or rejected term" in rec_note


@pytest.mark.parametrize("reason", WINDOW + NO_WINDOW)
def test_nothing_in_the_block_reads_as_a_computed_total(env, reason):
    """No matched, surplus, rejected, CFE or emissions figure: every numeric leaf of the
    block is certificate energy or a count, never a result the matcher did not
    compute. And no top-level key the report page lifts into a KPI tile or a badge."""
    client, hdr, period, _ = env
    _register_two(client, hdr)
    body = _report(client, hdr, _scenario(client, hdr, period, reason))
    paths = []

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for v in node:
                walk(v, path)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            paths.append(path)
    walk(body["certificates"], "certificates")
    assert paths
    for p in paths:
        words = set(p.replace(".", "_").split("_"))
        assert not words & {"matched", "surplus", "rejected", "cfe", "emissions",
                            "score", "pct", "co2e"}, p
    for key in ("cfe", "emissions", "deliverability", "hours", "emissions_tco2e",
                "derivations", "disclosure_ready", "filing_ready", "ok", "blockers"):
        assert key not in body, key


# --- a mixed holding ---------------------------------------------------------------------

def _mixed(db, **dates):
    """Seven certificates against a period whose only load is meter m's hour 05 stored
    twice (so every loaded hour is withheld as ambiguous):

        placed    03         60 kWh   no load data in 03
        ambiguous 05         25 kWh   load withheld in 05
        split   19:30-20:30  12 kWh   6 in 19, 6 in 20 (no load data)
        straddle 23:00 the day before - 01:00, 30 kWh: 15 outside, 15 in 00
        retired   03         80 kWh   retired against another period
        outside   June       70 kWh   no hour in the period
        garbled   an unreadable window, 9 kWh

    In hours with no load scored 60 + 25 + 12 + 15 = 112; retired 80; unparseable 9;
    outside 70; straddling part outside 15. Sum 286 = held. Certificates: 7 held = 1
    retired + 1 unparseable + 1 outside + 4 placed.
    """
    org, p = _org_period(db, **dates)
    other = ReportingPeriod(organisation_id=org.id, label="D2",
                            start_date="2027-01-02", end_date="2027-01-02")
    db.add(other); db.commit(); db.refresh(other)
    db.add_all([HourlyLoad(organisation_id=org.id, metering_point="m", hour_start=s,
                           kwh=100.0, grid_region="GB") for s in (H[5], H[5] + "Z")])
    db.add_all([
        _cert(org.id, "placed", H[3], H[4], 60.0),
        _cert(org.id, "ambiguous", H[5], H[6], 25.0),
        _cert(org.id, "split", "2027-01-01T19:30:00", "2027-01-01T20:30:00", 12.0),
        _cert(org.id, "straddle", "2026-12-31T23:00:00", H[1], 30.0),
        _cert(org.id, "retired", H[3], H[4], 80.0, retired_for_period_id=other.id),
        _cert(org.id, "outside", "2027-06-01T00:00:00", "2027-06-01T01:00:00", 70.0),
        _cert(org.id, "garbled", "2027-01-01T03:00:00+garbage", H[4], 9.0),
    ])
    db.commit()
    return org, p


DATED = {"start_date": "2027-01-01", "end_date": "2027-01-01"}


def test_a_mixed_holding_is_accounted_for_once_when_the_period_is_unavailable(db):
    org, p = _mixed(db, **DATED)
    r = match(db, org.id, p.id)
    assert r["available"] is False and r["ambiguous_hours"] == 1
    c = r["certificates"]
    assert c["excluded"] == {"retired_for_another_period": 1, "unparseable_window": 1,
                             "outside_period": 1}
    # Placed by spreading, not excluded: split puts 6 + 6 in 19 and 20; straddle's
    # 30 kWh over 23:00-01:00 puts 15 in 00 and 15 the day before. 12 + 15 = 27.
    a = c["apportioned"]
    assert {k: a[k] for k in a if k not in ("rule", "note")} == {
        "certificates": 2, "kwh_in_period": 27.0, "matched_kwh": None,
        "with_apportioned_matching": None, "without_apportioned_matching": None,
        "listed": [
            {"certificate": "E/split", "production_start": "2027-01-01T19:30:00",
             "production_end": "2027-01-01T20:30:00", "hours_spread_over": 2,
             "kwh_in_period": 12.0, "matched_kwh": None},
            {"certificate": "E/straddle", "production_start": "2026-12-31T23:00:00",
             "production_end": H[1], "hours_spread_over": 2, "kwh_in_period": 15.0,
             "matched_kwh": None}]}
    block = c["in_hours_with_no_scored_load"]
    assert (block["kwh"], block["certificates"], block["hours"],
            block["hours_without_load_data"], block["hours_withheld_as_ambiguous"]) == (
        112.0, 4, 5, 4, 1)
    assert [(h["hour"], h["kwh"], h["why"]) for h in block["hours_listed"]] == [
        (H[0], 15.0, NO_DATA), (H[3], 60.0, NO_DATA), (H[5], 25.0, AMBIGUOUS),
        (H[19], 6.0, NO_DATA), (H[20], 6.0, NO_DATA)]
    assert block["certificate_refs"] == ["E/ambiguous", "E/placed", "E/split",
                                         "E/straddle"]
    rec = c["reconciliation"]
    assert (rec["certificates_held"], rec["certificates_held_kwh"]) == (7, 286.0)
    assert rec["terms"] == [
        {"term": "in_hours_with_no_scored_load", "kwh": 112.0, "published_as": IN_HOURS},
        {"term": "retired_for_another_period", "kwh": 80.0, "certificates": 1},
        {"term": "unparseable_window", "kwh": 9.0, "certificates": 1},
        {"term": "outside_period", "kwh": 70.0, "certificates": 1},
        {"term": "outside_period_part_of_certificates_straddling_its_edge",
         "kwh": 15.0, "certificates": 1}]
    assert block["kwh"] == rec["terms"][0]["kwh"]          # the published figure, read back
    assert (rec["sum_of_terms_kwh"], rec["difference_kwh"], rec["reconciles"]) == (
        286.0, 0.0, True)
    assert rec["certificate_count"] == {
        "held": 7, "retired_for_another_period": 1, "unparseable_window": 1,
        "outside_period": 1, "placed_in_the_period": 4}


def test_a_mixed_holding_against_an_undated_period_is_never_called_outside_it(db):
    """Same holding, period with no dates. Retired elsewhere and unreadable windows are
    known; the other five (June's included) cannot be placed, so none is outside."""
    org, p = _mixed(db)
    r = match(db, org.id, p.id)
    assert r["available"] is False and "cannot be scoped" in r["reason"]
    c = r["certificates"]
    assert c["excluded"] == {"retired_for_another_period": 1, "unparseable_window": 1,
                             "period_cannot_be_scoped": 5}
    # Two of the five span two hours, but with no hour of the period to place them in,
    # how many are spread over it is unknown: None, where the count used to read 0.
    a = c["apportioned"]
    assert (a["certificates"], a["kwh_in_period"], a["listed"]) == (None, None, None)
    block = c["period_cannot_be_scoped"]
    assert (block["kwh"], block["certificates"], block["certificate_refs"]) == (
        197.0, 5, ["E/ambiguous", "E/outside", "E/placed", "E/split", "E/straddle"])
    rec = c["reconciliation"]
    assert rec["terms"] == [
        {"term": "retired_for_another_period", "kwh": 80.0, "certificates": 1},
        {"term": "unparseable_window", "kwh": 9.0, "certificates": 1},
        {"term": "period_cannot_be_scoped", "kwh": 197.0, "certificates": 5}]
    assert (rec["certificates_held"], rec["certificates_held_kwh"], rec["reconciles"]) == (
        7, 286.0, True)


def test_another_organisations_certificates_are_not_listed(db):
    """The block reads the asking organisation's certificates only."""
    org, p = _mixed(db, **DATED)
    stranger = Organisation(name="Stranger")
    db.add(stranger); db.commit(); db.refresh(stranger)
    db.add(_cert(stranger.id, "theirs", H[3], H[4], 1000.0))
    db.commit()
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert (rec["certificates_held"], rec["certificates_held_kwh"]) == (7, 286.0)
    rec = match(db, stranger.id, p.id)["certificates"]["reconciliation"]   # not theirs
    assert (rec["certificates_held"], rec["certificates_held_kwh"]) == (1, 1000.0)
    assert rec["terms"][-1] == {"term": "period_cannot_be_scoped", "kwh": 1000.0,
                                "certificates": 1}


# --- a breakdown that does not add up is not shown ---------------------------------------

def _alter(monkeypatch, alter):
    """Run the unavailable block on `_certificates_by_hour`'s output passed through
    `alter`."""
    import app.services.hourly_certificates as hc
    original = hc._certificates_by_hour
    monkeypatch.setattr(hc, "_certificates_by_hour",
                        lambda *a, **k: alter(*original(*a, **k)))


def test_an_unavailable_breakdown_that_loses_energy_is_not_shown(db, monkeypatch):
    org, p = _mixed(db, **DATED)
    _alter(monkeypatch, lambda by_hour, *rest: (
        {k: v for k, v in by_hour.items() if k != (H[3], "GB")}, *rest))
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is False and rec["terms"] is None
    assert "sum_of_terms_kwh" not in rec and "certificate_count" not in rec
    assert (rec["certificates_held_kwh"], rec["unaccounted_kwh"]) == (286.0, 60.0)
    assert ("the report's certificate figures add up to 226.0 kWh against 286.0 kWh "
            "held, 60.0 kWh apart") in rec["withheld_reason"]
    assert "the certificate figures in this block should not be relied on" in rec[
        "withheld_reason"]


def test_an_unscoped_breakdown_that_miscounts_is_not_shown(db, monkeypatch):
    org, p = _mixed(db)
    _alter(monkeypatch, lambda by_hour, excluded, unplaced: (
        by_hour, {**excluded, "period_cannot_be_scoped": 6}, unplaced))
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is False and rec["terms"] is None
    assert (rec["unaccounted_kwh"], rec["unaccounted_certificates"]) == (0.0, -1)
    assert "8 certificates are placed in a category against 7 held" in rec[
        "withheld_reason"]


def test_an_unscoped_breakdown_that_loses_energy_is_not_shown(db, monkeypatch):
    org, p = _mixed(db)
    _alter(monkeypatch, lambda by_hour, excluded, unplaced: (
        by_hour, excluded, {**unplaced, "period_cannot_be_scoped_kwh": 127.0}))
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is False and rec["unaccounted_kwh"] == 70.0
