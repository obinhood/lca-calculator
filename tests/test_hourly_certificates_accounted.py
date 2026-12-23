"""Every certificate the organisation holds is accounted for once in the hourly report.

The matcher walks the hours that have load. A certificate produced in an hour with no
load scored was drawn by nothing, left over in nothing and rejected by nothing, so
matched, surplus and rejected all read 0 and the certificate was in no figure of the
report: certificates the tenant holds vanished from it, unexplained.

Reproduced on main (55234b6) through the endpoint, on a fresh database: load 100 kWh an
hour in hours 00-19 of a day, a 37 kWh certificate registered for hour 22. No numeric
leaf of the payload (hourly series included) is 37, its ref appears nowhere, and
matched + surplus + rejected = 0.

Now such a certificate has its own category: whether it would have matched is unknown,
so it is none of matched, surplus or rejected, and it reduces nothing. `deliverability`
and `certificates` say what they cover. And a reconciliation that is checked, not just
printed: certificates held = matched + surplus + rejected + in hours with no scored load
+ retired for another period + unparseable window + outside the period (whole
certificates, and the part of one straddling its edge), to publication precision. A
breakdown that does not add up is not shown.

Imports of the new module are inside the tests that need them, so that on main each
test FAILS rather than the file failing to collect.
"""
import csv
import io
import math

import pytest

from app.models import (
    GranularCertificate, HourlyGridIntensity, HourlyLoad, Organisation, ReportingPeriod,
)
from app.services.hourly_scope2 import match
from tests.green_button_util import api_env

H = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]
NO_DATA = "no meter has load data in this hour"
AMBIGUOUS = "this hour's load is withheld as ambiguous (see hour_coverage.ambiguous_load)"


# --- fixtures --------------------------------------------------------------------------

def _org_period(db):
    org = Organisation(name="Certificates")
    db.add(org); db.commit(); db.refresh(org)
    p = ReportingPeriod(organisation_id=org.id, label="D1",
                        start_date="2027-01-01", end_date="2027-01-01")
    db.add(p); db.commit(); db.refresh(p)
    return org, p


def _loads(org_id, hours, kwh=100.0, point="m"):
    return [HourlyLoad(organisation_id=org_id, metering_point=point, hour_start=h,
                       kwh=kwh, grid_region="GB") for h in hours]


def _intensity(hours, region="GB"):
    return [HourlyGridIntensity(grid_region=region, hour_start=h, source="T",
                                kg_co2e_per_kwh_average=0.4,
                                kg_co2e_per_kwh_residual=0.5) for h in hours]


def _cert(org_id, ref, start, end, kwh, region="GB", intensity=0.0, **kw):
    return GranularCertificate(
        organisation_id=org_id, issuer="E", certificate_ref=ref, production_start=start,
        production_end=end, kwh=kwh, technology="wind", grid_region=region,
        kg_co2e_per_kwh=intensity, **kw)


def _at(payload, path):
    for key in path.split("."):
        payload = payload[key]
    return payload


@pytest.fixture
def env():
    yield from api_env()


def _api_add(*rows_for):
    """Rows written into the API's database; each argument maps the org id to rows."""
    from app import main as main_mod
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    try:
        org_id = s.query(Organisation).one().id
        for make in rows_for:
            s.add_all(make(org_id))
        s.commit()
    finally:
        s.close()


def _report(client, hdr, period, **params):
    r = client.get("/reports/hourly_scope2", headers=hdr,
                   params={"reporting_period_id": period, **params})
    assert r.status_code == 200, r.text
    return r.json()


# --- the defect: a certificate in an hour with no load data ------------------------------

def test_a_certificate_in_an_hour_with_no_load_data_is_accounted_for(env):
    """The reproduction, through the endpoint. Main reported this certificate nowhere."""
    client, hdr, period, _ = env
    _api_add(lambda org: _loads(org, H[:20]), lambda org: _intensity(H))
    r = client.post("/hourly/certificates", headers=hdr, params={
        "issuer": "E", "certificate_ref": "NOLOAD-22", "production_start": H[22],
        "production_end": H[23], "kwh": 37.0, "grid_region": "GB"})
    assert r.status_code == 200, r.text
    body = _report(client, hdr, period, include_hours=True)

    block = body["certificates"]["in_hours_with_no_scored_load"]
    assert {k: block[k] for k in (
        "covers", "kwh", "certificates", "hours", "hours_without_load_data",
        "hours_withheld_as_ambiguous", "would_have_matched", "certificate_refs")} == {
        "covers": "hours_with_no_scored_load", "kwh": 37.0, "certificates": 1,
        "hours": 1, "hours_without_load_data": 1, "hours_withheld_as_ambiguous": 0,
        "would_have_matched": "cannot_determine", "certificate_refs": ["E/NOLOAD-22"]}
    assert block["hours_listed"] == [{"hour": H[22], "kwh": 37.0, "certificates": 1,
                                      "grid_regions": ["GB"], "why": NO_DATA}]
    # Not matched, not surplus, not rejected: unknown, said in plain words.
    assert body["cfe"]["matched_kwh"] == 0.0
    assert body["certificates"]["surplus_kwh_not_carried_forward"] == 0.0
    assert body["deliverability"]["rejected_undeliverable_kwh"] == 0.0
    assert "Whether it would have matched load is unknown" in block["note"]
    assert "not counted as matched, not counted as surplus" in block["note"]
    assert "it reduces nothing" in block["note"]
    rec = body["certificates"]["reconciliation"]
    assert (rec["reconciles"], rec["certificates_held"], rec["certificates_held_kwh"],
            rec["sum_of_terms_kwh"]) == (True, 1, 37.0, 37.0)


def test_a_certificate_with_no_load_scored_reduces_nothing(db):
    """Adding certificates in a no-load hour (22) and in an hour whose load is withheld as
    ambiguous (05) changes no CFE figure, no emissions figure, no surplus and no
    rejection. Holds on main too (it ignored them); it fails if the fix counts them."""
    org, p = _org_period(db)
    db.add_all(_loads(org.id, H[:20]) + _intensity(H))
    db.add(HourlyLoad(organisation_id=org.id, metering_point="m",
                      hour_start=H[5] + "Z", kwh=100.0, grid_region="GB"))
    db.commit()
    before = match(db, org.id, p.id)
    assert before["hour_coverage"]["ambiguous_hours"] == 1
    db.add_all([_cert(org.id, "N22", H[22], H[23], 37.0),
                _cert(org.id, "A05", H[5], H[6], 25.0)])
    db.commit()
    after = match(db, org.id, p.id)
    assert after["cfe"] == before["cfe"]
    assert after["emissions"] == before["emissions"]
    assert after["hours"] == before["hours"]
    for path in ("certificates.surplus_kwh_not_carried_forward",
                 "deliverability.rejected_undeliverable_kwh",
                 "deliverability.cross_region_matched_kwh"):
        assert _at(after, path) == _at(before, path) == 0.0, path


# --- the reconciliation -------------------------------------------------------------------

def _mixed(db):
    """Load 100 kWh an hour in hours 00-19 (meter m, GB); hour 05 also stored as "…Z", so
    it is withheld as ambiguous. Ten certificates, one per category:

        match      00      60 kWh GB    hour 00 matched (with straddle's 15): 75
        surplus    01     150 kWh GB    100 matched, 50 surplus
        reject     02      40 kWh FR    no link to GB: rejected 40
        noload     22      37 kWh GB    no load data in 22
        ambiguous  05      25 kWh GB    load withheld in 05
        split   19:30-20:30 12 kWh GB   6 matched in 19, 6 in 20 (no load data)
        straddle 23:00 the day before - 01:00, 30 kWh: 15 outside, 15 matched in 00
        retired    03      80 kWh GB    retired against another period
        outside    June    70 kWh GB    no hour in the period
        garbled    an unreadable window, 9 kWh

    matched 75 + 100 + 6 = 181; surplus 50; rejected 40; no load scored 37 + 25 + 6 = 68;
    retired 80; unparseable 9; outside 70; straddling part outside 15. Sum 513 = held.
    Certificates: 10 held = 1 retired + 1 unparseable + 1 outside + 7 placed.
    """
    org, p = _org_period(db)
    other = ReportingPeriod(organisation_id=org.id, label="D2",
                            start_date="2027-01-02", end_date="2027-01-02")
    db.add(other); db.commit(); db.refresh(other)
    db.add_all(_loads(org.id, H[:20]) + _intensity(H))
    db.add(HourlyLoad(organisation_id=org.id, metering_point="m",
                      hour_start=H[5] + "Z", kwh=100.0, grid_region="GB"))
    db.add_all([
        _cert(org.id, "match", H[0], H[1], 60.0, intensity=0.02),
        _cert(org.id, "surplus", H[1], H[2], 150.0),
        _cert(org.id, "reject", H[2], H[3], 40.0, region="FR"),
        _cert(org.id, "noload", H[22], H[23], 37.0),
        _cert(org.id, "ambiguous", H[5], H[6], 25.0),
        _cert(org.id, "split", "2027-01-01T19:30:00", "2027-01-01T20:30:00", 12.0),
        _cert(org.id, "straddle", "2026-12-31T23:00:00", H[1], 30.0),
        _cert(org.id, "retired", H[3], H[4], 80.0, retired_for_period_id=other.id),
        _cert(org.id, "outside", "2027-06-01T00:00:00", "2027-06-01T01:00:00", 70.0),
        _cert(org.id, "garbled", "2027-01-01T03:00:00+garbage", H[4], 9.0),
    ])
    db.commit()
    return org, p


def test_every_certificate_is_accounted_for_once_across_a_mixed_scenario(db):
    org, p = _mixed(db)
    r = match(db, org.id, p.id)
    rec = r["certificates"]["reconciliation"]

    assert rec["covers"] == "every_certificate_the_organisation_holds"
    assert (rec["certificates_held"], rec["certificates_held_kwh"]) == (10, 513.0)
    assert rec["terms"] == [
        {"term": "matched", "kwh": 181.0, "published_as": "cfe.matched_kwh"},
        {"term": "surplus_not_carried_forward", "kwh": 50.0,
         "published_as": "certificates.surplus_kwh_not_carried_forward"},
        {"term": "rejected_undeliverable", "kwh": 40.0,
         "published_as": "deliverability.rejected_undeliverable_kwh"},
        {"term": "in_hours_with_no_scored_load", "kwh": 68.0,
         "published_as": "certificates.in_hours_with_no_scored_load.kwh"},
        {"term": "retired_for_another_period", "kwh": 80.0, "certificates": 1},
        {"term": "unparseable_window", "kwh": 9.0, "certificates": 1},
        {"term": "outside_period", "kwh": 70.0, "certificates": 1},
        {"term": "outside_period_part_of_certificates_straddling_its_edge",
         "kwh": 15.0, "certificates": 1},
    ]
    # Each published term is the figure the report states at that path.
    for t in rec["terms"]:
        if "published_as" in t:
            assert _at(r, t["published_as"]) == t["kwh"], t["published_as"]
    assert (rec["sum_of_terms_kwh"], rec["difference_kwh"], rec["reconciles"]) == (
        513.0, 0.0, True)
    # Derived from publication precision: 9 half-units of the 6th decimal, plus the
    # resolution of a double at 513 kWh. Never a percentage of the holding.
    assert rec["tolerance_kwh"] == 9 * (0.5e-6 + math.ulp(513.0))
    assert rec["certificate_count"] == {
        "held": 10, "retired_for_another_period": 1, "unparseable_window": 1,
        "outside_period": 1, "placed_in_the_period": 7}

    block = r["certificates"]["in_hours_with_no_scored_load"]
    assert (block["certificates"], block["hours"], block["hours_without_load_data"],
            block["hours_withheld_as_ambiguous"]) == (3, 3, 2, 1)
    assert [(h["hour"], h["kwh"], h["why"]) for h in block["hours_listed"]] == [
        (H[5], 25.0, AMBIGUOUS), (H[20], 6.0, NO_DATA), (H[22], 37.0, NO_DATA)]
    assert block["certificate_refs"] == ["E/ambiguous", "E/noload", "E/split"]


def test_awkward_fractions_still_reconcile(db):
    """Shares that are not exact in binary — 100 kWh over three hours, a large
    certificate off the hour straddling the period's start, 0.1 + 0.2 kWh in a no-load
    hour — reconcile within the precision-derived tolerance: no false refusal."""
    org, p = _org_period(db)
    db.add_all(_loads(org.id, H[:3], kwh=7.3) + _intensity(H))
    db.add_all([
        _cert(org.id, "thirds", H[0], H[3], 100.0),
        _cert(org.id, "big", "2026-12-31T22:17:00", "2027-01-01T02:41:00", 1234567.891),
        _cert(org.id, "tenth", H[9], H[10], 0.1),
        _cert(org.id, "fifth", H[9], H[10], 0.2),
    ])
    db.commit()
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is True
    assert rec["certificates_held_kwh"] == round(100.0 + 1234567.891 + 0.1 + 0.2, 6)
    assert abs(rec["difference_kwh"]) <= rec["tolerance_kwh"] < 1e-5


def _drop_from(monkeypatch, alter):
    """Run the matcher on `_certificates_by_hour`'s output passed through `alter`."""
    import app.services.hourly_scope2 as hs
    original = hs._certificates_by_hour
    monkeypatch.setattr(hs, "_certificates_by_hour",
                        lambda *a, **k: alter(*original(*a, **k)))


def test_a_breakdown_that_loses_energy_is_not_shown(db, monkeypatch):
    """The defect class itself, re-introduced: certificate energy placed in no category
    (hour 22's 37 kWh dropped before matching). The report states the gap and withholds
    the breakdown rather than printing terms that do not add up."""
    org, p = _mixed(db)
    _drop_from(monkeypatch, lambda by_hour, *rest: (
        {k: v for k, v in by_hour.items() if k != (H[22], "GB")}, *rest))
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is False and rec["terms"] is None
    assert "sum_of_terms_kwh" not in rec and "certificate_count" not in rec
    assert (rec["certificates_held_kwh"], rec["unaccounted_kwh"]) == (513.0, 37.0)
    assert ("the report's certificate figures add up to 476.0 kWh against 513.0 kWh "
            "held, 37.0 kWh apart") in rec["withheld_reason"]


def test_a_breakdown_that_miscounts_certificates_is_not_shown(db, monkeypatch):
    """kWh can agree while a certificate is counted twice: the count partition is
    checked too."""
    org, p = _mixed(db)
    _drop_from(monkeypatch, lambda by_hour, excluded, unplaced: (
        by_hour, excluded, {**unplaced, "placed": unplaced["placed"] + 1}))
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is False and rec["terms"] is None
    assert (rec["unaccounted_kwh"], rec["unaccounted_certificates"]) == (0.0, -1)
    assert "11 certificates are placed in a category against 10 held" in rec[
        "withheld_reason"]


# --- labels ------------------------------------------------------------------------------

def test_deliverability_and_certificates_say_what_they_cover(db):
    org, p = _mixed(db)
    r = match(db, org.id, p.id)
    d, c = r["deliverability"], r["certificates"]
    assert (d["covers"], d["covers_applies_to"], d["covers_the_whole_period"]) == (
        "hours_with_load_data", ["cross_region_matched_kwh", "rejected_undeliverable_kwh"],
        False)
    assert "certificates.in_hours_with_no_scored_load" in d["note"]
    assert (c["covers"], c["covers_applies_to"], c["covers_the_whole_period"]) == (
        "hours_with_load_data", ["surplus_kwh_not_carried_forward"], False)
    assert c["coverage_note"].startswith(
        "surplus_kwh_not_carried_forward is over the load data that exists.")
    assert c["in_hours_with_no_scored_load"]["covers"] == "hours_with_no_scored_load"
    assert c["reconciliation"]["covers"] == "every_certificate_the_organisation_holds"


# --- positive control: a complete period -------------------------------------------------

def _complete(db):
    """Every hour loaded and priced. 100 kWh at 0.02 in each of hours 00-04, 150 kWh in
    06 (100 matched, 50 surplus), 40 kWh in FR in 07 (rejected)."""
    org, p = _org_period(db)
    db.add_all(_loads(org.id, H) + _intensity(H))
    db.add_all([_cert(org.id, f"C{i}", H[i], H[i + 1], 100.0, intensity=0.02)
                for i in range(5)])
    db.add_all([_cert(org.id, "S6", H[6], H[7], 150.0),
                _cert(org.id, "R7", H[7], H[8], 40.0, region="FR")])
    db.commit()
    return org, p


def test_a_complete_period_reports_the_same_certificate_figures_as_before(db):
    """Reads only keys main had, so it passes on main and on the fix alike. Matched
    500 + 100 = 600 of 2400 kWh; emissions 500 x 0.02 + 1800 x 0.5 = 910."""
    org, p = _complete(db)
    r = match(db, org.id, p.id)
    assert r["hour_coverage"]["complete"] is True
    cfe = r["cfe"]
    assert (cfe["matched_kwh"], cfe["unmatched_kwh"], cfe["cfe_score_pct"],
            cfe["hours_fully_matched"]) == (600.0, 1800.0, 25.0, 6)
    assert r["certificates"]["surplus_kwh_not_carried_forward"] == 50.0
    assert (r["deliverability"]["rejected_undeliverable_kwh"],
            r["deliverability"]["cross_region_matched_kwh"]) == (40.0, 0.0)
    assert r["certificates"]["excluded"] == {
        "retired_for_another_period": 0, "unparseable_window": 0, "outside_period": 0}
    assert r["emissions"]["hourly_market_based_kg_co2e"] == 910.0
    # No certificate here spans more than one hour, so matching without them changes
    # nothing: both sides of the comparison are the headline.
    a = r["certificates"]["apportioned"]
    assert (a["certificates"], a["kwh_in_period"], a["matched_kwh"], a["listed"]) == (
        0, 0.0, 0.0, [])
    side = {"cfe_score_pct": 25.0, "matched_kwh": 600.0, "hourly_market_based_kg_co2e": 910.0}
    assert a["with_apportioned_matching"] == side
    assert a["without_apportioned_matching"] == {**side, "withheld_reason": None}


def test_a_complete_period_has_nothing_unscored_and_reconciles(db):
    org, p = _complete(db)
    r = match(db, org.id, p.id)
    c = r["certificates"]
    assert c["covers_the_whole_period"] is True and c["coverage_note"] is None
    assert r["deliverability"]["covers_the_whole_period"] is True
    block = c["in_hours_with_no_scored_load"]
    assert (block["kwh"], block["certificates"], block["hours"], block["hours_listed"]) == (
        0.0, 0, 0, [])
    rec = c["reconciliation"]
    assert rec["reconciles"] is True
    assert [t["kwh"] for t in rec["terms"]] == [600.0, 50.0, 40.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    assert (rec["certificates_held"], rec["certificates_held_kwh"]) == (7, 690.0)


# --- every renderer of the payload ------------------------------------------------------

def test_every_renderer_handles_the_new_blocks(db, monkeypatch):
    """The JSON route is the only surface that serves this payload (it is not in the
    export registry). The generic CSV and PDF renderers are run over it anyway, with the
    breakdown shown and with it withheld, so registering it later cannot crash on the
    list of terms or the None that replaces it."""
    from app.reports.export import to_csv, to_pdf
    from pypdf import PdfReader

    org, p = _mixed(db)
    shown = match(db, org.id, p.id)
    rows = list(csv.reader(io.StringIO(to_csv(shown))))
    assert ["certificates", "in_hours_with_no_scored_load.kwh", "68.0"] in rows
    assert ["certificates", "reconciliation.terms[7].kwh", "15.0"] in rows
    assert ["certificates", "reconciliation.reconciles", "True"] in rows
    pdf = to_pdf(shown, framework_label="Hourly Scope 2", organisation="Certificates",
                 generated_at="2027-02-01T00:00:00")
    assert "Hourly Scope 2" in "".join(
        pg.extract_text() for pg in PdfReader(io.BytesIO(pdf)).pages)

    _drop_from(monkeypatch, lambda by_hour, *rest: (
        {k: v for k, v in by_hour.items() if k != (H[22], "GB")}, *rest))
    withheld = match(db, org.id, p.id)
    rows = list(csv.reader(io.StringIO(to_csv(withheld))))
    assert ["certificates", "reconciliation.terms", ""] in rows
    assert ["certificates", "reconciliation.unaccounted_kwh", "37.0"] in rows
    assert to_pdf(withheld, framework_label="Hourly Scope 2", organisation="Certificates",
                  generated_at="2027-02-01T00:00:00").startswith(b"%PDF")
