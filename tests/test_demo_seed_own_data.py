"""POST /demo/seed against an organisation's own data, and against other tenants.

The sample never writes onto, or declares a judgement over, an organisation's own data.
Its Scope 3 screen is declared over a whole reporting period, and a period covers every
activity the organisation dated inside it, so no screen of the sample's can be kept off
the organisation's own figures: the sample loads only into a workspace that holds
nothing of its own, and refuses any other with a 409 that names what it holds, writing
nothing. Its series are real series, one per site and fuel.
"""
from collections import defaultdict

import pytest

from tests.test_demo_seed import (  # noqa: F401  (migrated_db, shared: fixtures)
    _everything, _org, _rows_of, _sql, migrated_db, shared,
)

_DAY = [f"2025-06-15T{h:02d}:00:00" for h in range(24)]


def _csv(text):
    return {"file": ("mine.csv", text.encode(), "text/csv")}


def _own_activities(c, hdr, _org_id=None):
    return c.post("/activities/upload_csv", headers=hdr, files=_csv(
        "date,category,subcategory,description,quantity,unit,geo\n"
        "2025-03-15,electricity,,Plant electricity March,5000,kWh,GB\n"
        "2025-03-15,gas,,Plant gas March,7000,kWh,GB\n"))


def _own_load(c, hdr, _org_id=None, point="Plant", kwh=10.0):
    return c.post("/hourly/loads", headers=hdr, files=_csv(
        "hour_start,kwh,grid_region,metering_point\n"
        + "".join(f"{h},{kwh},GB,{point}\n" for h in _DAY)))


def _own_period(c, hdr, _org_id=None):
    # A UK fiscal year labelled as the sample labels its year: it does not hold the
    # sample's day (15 June 2025) or most of its activities.
    return c.post("/reporting_periods", headers=hdr, params={
        "label": "FY2025", "start_date": "2025-07-01", "end_date": "2026-06-30"})


def _own_declaration(c, hdr, _org_id=None):
    # Into a period with the sample's own label and dates: the period is the sample's,
    # the judgement over it is the organisation's.
    p = c.post("/reporting_periods", headers=hdr, params={
        "label": "FY2025", "start_date": "2025-01-01", "end_date": "2025-12-31"})
    assert p.status_code == 200, p.text
    return c.post("/scope3/declarations", headers=hdr, params={
        "reporting_period_id": p.json()["id"], "category": 15, "status": "not_applicable"},
        json={"justification": "We hold no investments of any kind in this period."})


def _own_certificate(c, hdr, _org_id=None):
    return c.post("/hourly/certificates", headers=hdr, params={
        "issuer": "Ofgem REGO", "certificate_ref": "R-0001",
        "production_start": "2025-06-15T12:00:00",
        "production_end": "2025-06-15T13:00:00", "kwh": 5.0, "grid_region": "GB"})


def _own_certificate_under_the_sample_issuer(c, hdr, org_id):
    # Under the reference the sample used to give this organisation: it is not the
    # sample's, whatever it is called.
    return c.post("/hourly/certificates", headers=hdr, params={
        "issuer": "EnergyTag (demo)", "certificate_ref": f"DEMO-ORG{org_id}-GC-12",
        "production_start": "2025-06-15T12:00:00",
        "production_end": "2025-06-15T13:00:00", "kwh": 1.0, "grid_region": "GB"})


def _own_meter(c, hdr, _org_id=None):
    return c.post("/hourly/meters", headers=hdr, params={"metering_point": "HQ"})


def _own_position(c, hdr, _org_id=None):
    return c.post("/finance/positions", headers=hdr, params={
        "investee_name": "Acme plc", "asset_class": "listed_equity", "currency": "GBP",
        "outstanding_amount": 1e6, "attribution_denominator": 1e8,
        "investee_scope1_tco2e": 500.0})


OWN_DATA = {
    "activities": (_own_activities, "activities"),
    "hourly load": (_own_load, "hourly_loads"),
    "a reporting period": (_own_period, "reporting_periods"),
    "a Scope 3 declaration": (_own_declaration, "scope3_category_declarations"),
    "a certificate": (_own_certificate, "granular_certificates"),
    "a certificate under the sample's issuer": (
        _own_certificate_under_the_sample_issuer, "granular_certificates"),
    "a registered meter": (_own_meter, "hourly_meters"),
    "a financed position": (_own_position, "financed_positions"),
}


@pytest.mark.parametrize("kind", list(OWN_DATA))
def test_the_sample_refuses_a_workspace_that_holds_data_of_its_own(shared, kind):
    """Each of these used to be loaded over: the organisation's own electricity and gas
    enrolled under the sample's series keys as the engine, the FY2025 Scope 3 screen
    declared with the sample's justifications (Cat 15 'not applicable' beside its own
    financed positions), its own fiscal FY2025 taken as the sample's year, and the
    sample's load put under its own meter."""
    client, path = shared
    org_id, hdr = _org(client, "Alpha")
    made, table = OWN_DATA[kind]
    own = made(client, hdr, org_id)
    assert own.status_code == 200, own.text
    before = _everything(path)

    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 409, r.text[:400]
    assert _everything(path) == before
    detail = r.json()["detail"]
    assert "empty workspace" in detail and "nothing was loaded" in detail, detail
    held = r.json()["error"]["context"]["own_data"]
    assert held.get(table, 0) >= 1, held
    assert client.get("/runs", headers=hdr).json()["runs"] == []


def test_another_organisations_data_never_blocks_the_sample(shared):
    """The control: the same data, held by another organisation, leaves this one empty."""
    client, path = shared
    bravo_id, bravo = _org(client, "Bravo")
    for made, _table in OWN_DATA.values():
        assert made(client, bravo, bravo_id).status_code == 200
    org_id, hdr = _org(client, "Alpha")
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 200, r.text[:400]
    assert _rows_of(path, org_id)["granular_certificates"] == 11


def test_the_refusal_names_a_period_that_does_not_hold_the_sample(shared):
    """ensure_period took the organisation's FY2025 for the sample's without reading its
    dates: the sample's hourly day and its 11 retired certificates fell outside the
    period the answer named, and its report said there was no hourly data."""
    client, path = shared
    _org_id, hdr = _org(client, "Alpha")
    assert _own_period(client, hdr).status_code == 200
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 409, r.text[:400]
    assert "FY2025 (2025-07-01 to 2026-06-30)" in r.json()["detail"], r.json()["detail"]


def test_the_sample_year_is_never_a_period_with_other_dates(db):
    from app.models import Organisation, ReportingPeriod
    from app.services.demo_seed import ensure_period, ensure_prior_period
    org = Organisation(name="Fiscal"); db.add(org); db.commit(); db.refresh(org)
    db.add(ReportingPeriod(organisation_id=org.id, label="FY2025",
                           start_date="2025-07-01", end_date="2026-06-30"))
    db.add(ReportingPeriod(organisation_id=org.id, label="FY2024",
                           start_date="2024-04-06", end_date="2025-04-05"))
    db.commit()
    got = [ensure_period(db, org.id), ensure_prior_period(db, org.id)]
    assert [(p.label, p.start_date, p.end_date) for p in got] == [
        ("FY2025", "2025-01-01", "2025-12-31"), ("FY2024", "2024-01-01", "2024-12-31")]


# --- its series are real series -----------------------------------------------------------

def test_each_site_and_fuel_is_its_own_series_and_the_screen_says_so(shared):
    """seed_series_keys gave every electricity row, HQ's and the Workshop's, the key
    'demo:electricity:HQ': two sites merged into one series, against the rule that a key
    says 'these rows are the same meter over time'."""
    client, path = shared
    org_id, hdr = _org(client, "Alpha")
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 200, r.text[:400]
    sites, totals = defaultdict(set), defaultdict(float)
    for desc, cat, key, actor, qty in _sql(
            path, "SELECT description, category, series_key, series_key_actor, quantity "
                  "FROM activities WHERE organisation_id = ? AND series_key IS NOT NULL",
            org_id):
        # The site is written in one place, the row's description: read from there.
        sites[key].add((desc.split(" ")[0], cat, actor))
        totals[key] += qty
    assert dict(sites) == {
        "demo:electricity:HQ": {("HQ", "electricity", "engine")},
        "demo:electricity:Workshop": {("Workshop", "electricity", "engine")},
        "demo:gas:HQ": {("HQ", "gas", "engine")}}
    enrolment = client.get("/activities/series", headers=hdr).json()
    assert (enrolment["distinct_series"], enrolment["activities_enrolled"]) == (3, 36)

    # The period-over-period screen the sample shows, pinned. FY2024 holds none of the
    # sample, so no series is compared and each is new: three, where there were two.
    seeded = r.json()["also_seeded"]
    screen = client.get("/reports/series_screen", headers=hdr, params={
        "current_period_id": seeded["reporting_period"]["id"],
        "baseline_period_id": seeded["prior_period"]["id"]}).json()
    assert (screen["available"], screen["status"], screen["series_absent"]) == (
        False, "no_comparable_series", [])
    new = [(s["series_key"], s["unit"], s["current_quantity"]) for s in screen["series_new"]]
    assert new == [("demo:electricity:HQ", "kWh", 40450.0),
                   ("demo:electricity:Workshop", "kWh", 28300.0),
                   ("demo:gas:HQ", "kWh", 40350.0)]
    assert {k: q for k, _u, q in new} == dict(totals)       # what it screens, reproduced
