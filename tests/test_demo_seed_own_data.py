"""POST /demo/seed against an organisation's own data, and against other tenants.

The sample never writes onto, or declares a judgement over, an organisation's own data.
Its Scope 3 screen is declared over a whole reporting period, and a period covers every
activity the organisation dated inside it, so no screen of the sample's can be kept off
the organisation's own figures: the sample loads only into a workspace that holds
nothing of its own, and refuses any other with a 409 that names what it holds, writing
nothing. Its series are real series, one per site and fuel. And no other tenant can
block it: its certificate references cannot be predicted, and its grid intensities
price only its own load.
"""
import shutil
import sqlite3
import threading
from collections import defaultdict
from contextlib import closing

import pytest
from sqlalchemy.exc import OperationalError

from tests.test_demo_seed import (  # noqa: F401  (migrated_db, shared: fixtures)
    _api_over, _everything, _org, _rows_of, _sql, migrated_db, shared,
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


# --- a frozen year, a busy database --------------------------------------------------------

def test_a_frozen_sample_year_is_a_409_that_names_it(shared, monkeypatch):
    """It was a 500, 'failed at the final calculation', which named no period."""
    from app.services import calc
    client, path = shared
    _org_id, hdr = _org(client, "Alpha")
    first = client.post("/demo/seed", headers=hdr)
    assert first.status_code == 200, first.text[:400]
    fy = first.json()["also_seeded"]["reporting_period"]["id"]
    assert client.post(f"/reporting_periods/{fy}/freeze", headers=hdr).status_code == 200
    before = _everything(path)
    computed, real = [], calc.compute_co2e
    monkeypatch.setattr(calc, "compute_co2e",
                        lambda *a, **kw: computed.append(kw) or real(*a, **kw))

    again = client.post("/demo/seed", headers=hdr)
    assert again.status_code == 409, again.text[:400]
    assert _everything(path) == before
    assert computed == []                   # refused before anything was computed
    detail = again.json()["detail"]
    assert "FY2025" in detail and "frozen" in detail and "nothing was loaded" in detail, \
        detail
    assert again.json()["error"]["context"]["frozen_period"]["id"] == fy


def test_a_year_frozen_while_the_sample_loads_is_a_409_too(shared, monkeypatch):
    """Frozen between the look and the final run: the engine refuses the run, and the
    answer says why instead of 'failed at the final calculation'."""
    from app.services import demo_seed
    client, path = shared
    _org_id, hdr = _org(client, "Alpha")
    real = demo_seed.seed_scope3_declarations

    def and_freeze(db, organisation_id, period_id, **kw):
        out = real(db, organisation_id, period_id, **kw)
        from app.models import ReportingPeriod
        db.get(ReportingPeriod, period_id).frozen = True
        db.flush()
        return out
    monkeypatch.setattr(demo_seed, "seed_scope3_declarations", and_freeze)
    before = _everything(path)
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 409, r.text[:400]
    assert _everything(path) == before
    assert "frozen" in r.json()["detail"] and "FY2025" in r.json()["detail"], r.json()


def test_a_busy_database_is_a_503_that_says_to_retry(migrated_db, tmp_path):
    """Another connection holding SQLite's write lock past the busy timeout read
    'Saving the sample data failed' (500)."""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from app import main as main_mod
    from app.database import _make_engine
    path = tmp_path / "busy.db"
    shutil.copy(migrated_db, path)
    # The app's engine, with a short busy timeout so the test does not wait 5 s.
    engine = _make_engine(f"sqlite:///{path}",
                          connect_args={"check_same_thread": False, "timeout": 0.2})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        client = TestClient(main_mod.app, raise_server_exceptions=False)
        org_id, hdr = _org(client, "Alpha")
        with closing(sqlite3.connect(path, isolation_level=None)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            answer = {}
            t = threading.Thread(target=lambda: answer.__setitem__(
                "r", client.post("/demo/seed", headers=hdr)))
            t.start()
            t.join(30)
            holder.execute("ROLLBACK")
        r = answer["r"]
        assert r.status_code == 503, r.text[:400]
        assert "busy" in r.json()["detail"] and "try again" in r.json()["detail"].lower()
        assert "nothing was loaded" in r.json()["detail"], r.json()["detail"]
        assert _rows_of(path, org_id)["activities"] == 0
        # The control: the lock released, the same request loads the sample.
        assert client.post("/demo/seed", headers=hdr).status_code == 200
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()


class _PgLockError(Exception):
    """What psycopg2 raises for a lock refused: the SQLSTATE in `pgcode`."""
    def __init__(self, pgcode):
        super().__init__(f"SQLSTATE {pgcode}")
        self.pgcode = pgcode


@pytest.mark.parametrize("pgcode", ["40P01", "40001", "55P03"])
def test_a_lock_postgresql_refuses_inside_a_step_is_a_503(shared, monkeypatch, pgcode):
    """A deadlock, a serialization failure or a lock not available, inside a step."""
    from app.services import demo_seed
    client, path = shared
    _org_id, hdr = _org(client, "Alpha")

    def refused(*_a, **_kw):
        raise OperationalError("INSERT INTO hourly_loads ...", {}, _PgLockError(pgcode))
    monkeypatch.setattr(demo_seed, "seed_hourly", refused)
    before = _everything(path)
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 503, r.text[:400]
    assert _everything(path) == before
    assert r.json()["error"]["context"]["failed_step"] == "the hourly Scope 2 day"


# --- no other tenant can block it ------------------------------------------------------------

def _refs(path, org_id):
    return sorted(r for (r,) in _sql(
        path, "SELECT issuer || '/' || certificate_ref FROM granular_certificates "
              "WHERE organisation_id = ?", org_id))


def test_no_other_tenant_can_predict_or_take_the_samples_references(shared, tmp_path):
    """Any tenant could register 'EnergyTag (demo)/DEMO-ORG<n>-GC-hh' for an organisation
    id not yet used, and that organisation's sample was then refused with a 409."""
    client, path = shared
    _bravo_id, bravo = _org(client, "Bravo")
    org_id, hdr = _org(client, "Alpha")
    # What the sample gives Alpha, measured in a scratch copy where Alpha has its id.
    scratch = tmp_path / "scratch.db"
    shutil.copy(path, scratch)
    with _api_over(scratch) as dry:
        assert dry.post("/demo/seed", headers=hdr).status_code == 200
    predicted = _refs(scratch, org_id)
    assert len(predicted) == 11
    # Bravo takes every reference it could predict: the measured ones, and the scheme's
    # for Alpha's id and the next ones.
    legacy = [f"EnergyTag (demo)/DEMO-ORG{n}-GC-{h:02d}"
              for n in range(org_id, org_id + 3) for h in range(7, 18)]
    for ref in sorted(set(predicted + legacy)):
        issuer, cert = ref.split("/", 1)
        taken = client.post("/hourly/certificates", headers=bravo, params={
            "issuer": issuer, "certificate_ref": cert,
            "production_start": "2025-06-15T12:00:00",
            "production_end": "2025-06-15T13:00:00", "kwh": 1.0, "grid_region": "GB"})
        assert taken.status_code == 200, taken.text
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 200, r.text[:400]
    mine = _refs(path, org_id)
    assert len(mine) == 11 and not set(mine) & set(predicted + legacy), mine
    held = _sql(path, "SELECT COUNT(*), SUM(kwh) FROM granular_certificates "
                      "WHERE organisation_id = ?", org_id)[0]
    assert held == (11, 624.0)


def test_the_samples_references_stay_its_own_when_it_is_loaded_again(shared):
    """Stable for the same organisation: its load deleted and the sample loaded again,
    it keeps the certificates it holds, under the same references, and adds none."""
    client, path = shared
    org_id, hdr = _org(client, "Alpha")
    first = client.post("/demo/seed", headers=hdr)
    assert first.status_code == 200, first.text[:400]
    before = _sql(path, "SELECT id, certificate_ref FROM granular_certificates "
                        "WHERE organisation_id = ? ORDER BY id", org_id)
    assert client.delete("/hourly/loads", headers=hdr,
                         params={"metering_point": "HQ"}).status_code == 200
    again = client.post("/demo/seed", headers=hdr)
    assert again.status_code == 200, again.text[:400]
    assert _sql(path, "SELECT id, certificate_ref FROM granular_certificates "
                      "WHERE organisation_id = ? ORDER BY id", org_id) == before


def test_a_workspace_seeded_before_this_still_takes_a_second_click(shared):
    """Workspaces seeded earlier hold the sample as it was written then: certificates
    under the references of the time (DEMO-GC-<hour> for everyone, then
    DEMO-ORG<id>-GC-<hour>) and a screen with no actor stamped. They hold nothing of
    their own, so loading again is a 200 that adds nothing but its two runs: no
    certificate twice, though their references are not ones the seed draws now."""
    client, path = shared
    org_id, hdr = _org(client, "Alpha")
    assert client.post("/demo/seed", headers=hdr).status_code == 200
    with closing(sqlite3.connect(path)) as c:
        c.execute("UPDATE granular_certificates SET certificate_ref = CASE WHEN "
                  "production_start < '2025-06-15T12' THEN 'DEMO-GC-' ELSE 'DEMO-ORG' || "
                  "organisation_id || '-GC-' END || substr(production_start, 12, 2) "
                  "WHERE organisation_id = ?", (org_id,))
        c.execute("UPDATE scope3_category_declarations SET declared_actor = NULL "
                  "WHERE organisation_id = ?", (org_id,))
        c.commit()
    assert client.delete("/hourly/loads", headers=hdr,
                         params={"metering_point": "HQ"}).status_code == 200
    before = _rows_of(path, org_id)
    again = client.post("/demo/seed", headers=hdr)
    assert again.status_code == 200, again.text[:400]
    after = _rows_of(path, org_id)
    assert {k: after[k] - before[k] for k in after if k != "emission_line_items"} == {
        "activities": 0, "calculation_runs": 2, "reporting_periods": 0, "hourly_loads": 24,
        "granular_certificates": 0, "scope3_category_declarations": 0,
        "mapping_audit_events": 0}
    assert len({r for (r,) in _sql(path, "SELECT certificate_ref FROM granular_certificates "
                                         "WHERE organisation_id = ?", org_id)}) == 11
    answered = again.json()["also_seeded"]["hourly_scope2"]["certificate_kwh"]
    assert _sql(path, "SELECT SUM(kwh) FROM granular_certificates WHERE organisation_id = ?",
                org_id)[0][0] == answered == 624.0


def test_the_answer_reconciles_with_what_was_stored(shared):
    """The answer's hourly figures are the rows the sample holds, and the report's."""
    client, path = shared
    org_id, hdr = _org(client, "Alpha")
    body = client.post("/demo/seed", headers=hdr).json()
    fy = body["also_seeded"]["reporting_period"]["id"]
    hourly = body["also_seeded"]["hourly_scope2"]
    certs = _sql(path, "SELECT SUM(kwh) FROM granular_certificates WHERE "
                       "organisation_id = ? AND retired_for_period_id = ?", org_id, fy)[0][0]
    hours, load = _sql(path, "SELECT COUNT(*), SUM(kwh) FROM hourly_loads WHERE "
                             "organisation_id = ?", org_id)[0]
    assert (hourly["hours"], hourly["load_kwh"], hourly["certificate_kwh"]) == (
        hours, load, certs)
    report = client.get("/reports/hourly_scope2", headers=hdr,
                        params={"reporting_period_id": fy}).json()
    assert report["cfe"]["total_load_kwh"] == load


# --- the sample's grid intensities price only the sample ----------------------------------

def _june_15(client, hdr):
    p = client.post("/reporting_periods", headers=hdr, params={
        "label": "15 June", "start_date": "2025-06-15", "end_date": "2025-06-15"})
    assert p.status_code == 200, p.text
    return p.json()["id"]


def _report(client, hdr, period_id):
    return client.get("/reports/hourly_scope2", headers=hdr, params={
        "reporting_period_id": period_id}).json()


def test_another_organisations_load_is_not_priced_by_the_samples_grid(shared):
    """The sample's grid intensities (source DEMO, GB, 15 June 2025) are reference rows
    every tenant's report reads: Bravo's own GB load on that day was priced at the
    sample's residual rate, and its report published a total, 74.4 kg."""
    client, path = shared
    _alpha_id, alpha = _org(client, "Alpha")
    seeded = client.post("/demo/seed", headers=alpha)
    assert seeded.status_code == 200, seeded.text[:400]
    _bravo_id, bravo = _org(client, "Bravo")
    assert _own_load(client, bravo).status_code == 200
    em = _report(client, bravo, _june_15(client, bravo))["emissions"]
    assert em["hourly_market_based_kg_co2e"] is None
    assert (em["unpriced_kwh"], em["unpriced_hours"]) == (240.0, 24)
    assert em["hours_with_load_data"]["unmatched_at_residual_kg_co2e"] == 0.0
    assert any(g.startswith("GB (") and "sample" in g for g in em["residual_gaps"]), \
        em["residual_gaps"]
    # The sample's own day is still priced by them.
    fy = seeded.json()["also_seeded"]["reporting_period"]["id"]
    alpha_report = _report(client, alpha, fy)["emissions"]
    assert alpha_report["unpriced_kwh"] == 0.0
    assert alpha_report["hours_with_load_data"]["unmatched_at_residual_kg_co2e"] > 0


def test_a_grid_rate_that_is_not_the_samples_prices_that_load(shared, monkeypatch):
    """The control varies the cause, the rate's source: an operator's GB rates for the
    day price Bravo's load, where the sample's did not."""
    import os
    client, path = shared
    assert client.post("/demo/seed", headers=_org(client, "Alpha")[1]).status_code == 200
    _bravo_id, bravo = _org(client, "Bravo")
    assert _own_load(client, bravo).status_code == 200
    monkeypatch.setitem(os.environ, "ADMIN_API_KEY", "operator-test-key")
    for hour in _DAY:
        made = client.post("/reference/hourly_grid_intensity", headers={
            "X-Admin-Key": "operator-test-key"}, params={
            "grid_region": "GB", "hour_start": hour, "kg_co2e_per_kwh_average": 0.2,
            "kg_co2e_per_kwh_residual": 0.4, "source": "OPERATOR", "version": "1"})
        assert made.status_code == 200, made.text
    em = _report(client, bravo, _june_15(client, bravo))["emissions"]
    assert em["unpriced_kwh"] == 0.0
    assert em["hours_with_load_data"]["unmatched_at_residual_kg_co2e"] == pytest.approx(96.0)


def test_the_samples_grid_never_prices_load_of_the_organisations_own(shared):
    """Inside a workspace that holds the sample too: an hour in which its own meter has
    load beside the sample's is not priced by the sample's rates."""
    client, path = shared
    _org_id, hdr = _org(client, "Alpha")
    assert client.post("/demo/seed", headers=hdr).status_code == 200
    assert _own_load(client, hdr, point="Plant").status_code == 200
    em = _report(client, hdr, _june_15(client, hdr))["emissions"]
    assert em["unpriced_hours"] == 24 and em["hourly_market_based_kg_co2e"] is None, em
