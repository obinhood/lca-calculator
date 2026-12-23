"""An hourly certificate, grid-intensity row or deliverability link is stored once,
whatever its spelling; a certificate is retired only against a period it belongs to; and
every hourly write refuses what the report could not use.

Reproduced on main (a0c23bb) through the API:
  * 'EnergyTagCo '/'GC-0001', 'energytagco'/'GC-0001' and the reference with a space
    around it were each a second certificate (200), every copy matched: the CFE score and
    the market-based figure moved with every spelling, and so did an accent sent
    decomposed (NFD), on this branch too until it composed identities;
  * a grid rate published again as 'gb' or ' GB' (same hour, source and version) was 200
    and replaced the rate in force for every tenant;
  * a deliverability pair declared twice was a 500, and again as 'fr'->'gb' a second row;
  * a blank region was stored on a certificate and on a link, and a link from '' made a
    region-less certificate count as matched;
  * a certificate was retired against a period it was not produced in (200), so it
    counted in no period's report, and against a period with no dates;
  * a 9,000-hour certificate window, a kWh or kg/kWh near 1e308, and load rows summing
    past the floats were stored, and the report then answered 500;
  * a certificate registered in error could never be removed.

Every expected figure is worked by hand in the test. The races are in
test_hourly_certificate_races.py, the migration in test_hourly_certificates_migration.py.
"""
import io
import unicodedata
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base, _make_engine
from app.models import ReportingPeriod

ADMIN = "hcert-admin-key"
H = [f"2027-01-01T{h:02d}:00:00" for h in range(24)] + ["2027-01-02T00:00:00"]
# The day's load: 300 kWh in hour 00, 100 in each of the other 23; 2,600 kWh in all.
LOAD = [300.0] + [100.0] * 23
# GB's rate every hour: average 0.2, residual 0.3 kg CO2e/kWh.
AVERAGE, RESIDUAL = 0.2, 0.3


def make_env(engine, monkeypatch):
    """The API over `engine`, with two organisations and the platform operator's key."""
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    # A 500 is an answer under test here, so it is returned rather than re-raised.
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    a = client.post("/organisations", params={"name": "Alpha"}).json()
    b = client.post("/organisations", params={"name": "Bravo"}).json()
    return SimpleNamespace(client=client, engine=engine, Session=Session,
                           a={"X-API-Key": a["api_key"]}, a_id=a["id"],
                           b={"X-API-Key": b["api_key"]}, b_id=b["id"],
                           admin={"X-Admin-Key": ADMIN})


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield make_env(engine, monkeypatch)
    main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
    engine.dispose()


def cert(env, hdr, issuer="EnergyTagCo", ref="GC-0001", start=H[0], end=H[1], kwh=100.0,
         region="GB", **more):
    return env.client.post("/hourly/certificates", headers=hdr, params={
        "issuer": issuer, "certificate_ref": ref, "production_start": start,
        "production_end": end, "kwh": kwh, "grid_region": region, **more})


def period(env, hdr, label, start, end):
    r = env.client.post("/reporting_periods", headers=hdr, params={
        "label": label, "start_date": start, "end_date": end})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def the_day(env, hdr):
    """Period D1 (2027-01-01), the day's load in GB, and GB's rate in every hour."""
    rows = "\n".join(["hour_start,kwh,grid_region"]
                     + [f"{H[h]},{LOAD[h]},GB" for h in range(24)])
    r = env.client.post("/hourly/loads", headers=hdr,
                        files={"file": ("l.csv", io.BytesIO(rows.encode()), "text/csv")})
    assert r.status_code == 200 and r.json()["accepted"] == 24, r.text
    for h in range(24):
        r = rate(env, "GB", H[h], RESIDUAL)
        assert r.status_code in (200, 409), r.text       # 409: stored by the other tenant
    return period(env, hdr, "D1", "2027-01-01", "2027-01-01")


def rate(env, region, hour, residual, average=AVERAGE, source="FEED", version="1"):
    return env.client.post("/reference/hourly_grid_intensity", headers=env.admin, params={
        "grid_region": region, "hour_start": hour, "kg_co2e_per_kwh_average": average,
        "kg_co2e_per_kwh_residual": residual, "source": source, "version": version})


def report(env, hdr, period_id):
    r = env.client.get("/reports/hourly_scope2", headers=hdr,
                       params={"reporting_period_id": period_id})
    assert r.status_code == 200, r.text
    return r.json()


def figures(body):
    return (body["cfe"]["matched_kwh"], body["cfe"]["cfe_score_pct"],
            body["emissions"]["hourly_market_based_kg_co2e"])


def sql(env, query, **params):
    with env.engine.connect() as c:
        return [tuple(r) for r in c.execute(text(query), params)]


# One certificate of 100 kWh in hour 00 matches 100 of its 300 kWh: CFE 100 / 2,600 =
# 3.8462%, and the other 2,500 kWh are priced at the residual, 2,500 x 0.3 = 750.0 kg.
# Counted twice it would match 200: 7.6923% and 2,400 x 0.3 = 720.0 kg.
ONE_CERTIFICATE = (100.0, 3.8462, 750.0)


# --- H1: one certificate, one row ------------------------------------------------------

def test_one_certificate_is_one_row_whatever_its_spelling(env):
    d1 = the_day(env, env.a)
    first = cert(env, env.a)
    assert first.status_code == 200, first.text
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    for issuer, ref in (("EnergyTagCo ", "GC-0001"), ("EnergyTagCo", " GC-0001"),
                        ("EnergyTagCo", "GC-0001 "), ("energytagco", "GC-0001"),
                        ("ENERGYTAGCO\t", "GC-0001"), ("\u00a0EnergyTagCo", "GC-0001\n")):
        r = cert(env, env.a, issuer, ref)
        assert r.status_code == 409, (issuer, ref, r.text)
        assert f"already registered (id {first.json()['id']}, stored as " \
               f"EnergyTagCo/GC-0001)" in r.json()["detail"], r.text
    # Another organisation is told the certificate is held, not which row holds it.
    r = cert(env, env.b, "energyTagCo", " GC-0001")
    assert r.status_code == 409, r.text
    assert "already registered, by another organisation" in r.json()["detail"]
    assert f"id {first.json()['id']}" not in r.json()["detail"]
    assert sql(env, "SELECT organisation_id, issuer, certificate_ref FROM "
                    "granular_certificates") == [(env.a_id, "EnergyTagCo", "GC-0001")]
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE


def test_an_identity_is_stored_stripped_and_a_reference_keeps_its_case(env):
    r = cert(env, env.a, "  EnergyTagCo\t", "\u2003GC-0001  ")
    assert r.status_code == 200, r.text
    assert (r.json()["issuer"], r.json()["certificate_ref"]) == ("EnergyTagCo", "GC-0001")
    # No registry rule makes a reference case-insensitive: 'gc-0001' is another certificate.
    assert cert(env, env.a, "EnergyTagCo", "gc-0001").status_code == 200
    assert sql(env, "SELECT issuer, certificate_ref FROM granular_certificates ORDER BY id") \
        == [("EnergyTagCo", "GC-0001"), ("EnergyTagCo", "gc-0001")]


def test_one_certificate_is_one_row_however_its_accents_are_encoded(env):
    """'É' is one code point (U+00C9), or 'E' and a combining acute (U+0301), as text
    from macOS often comes: canonically equivalent, the same text by Unicode's own
    definition (UAX #15), shown alike. Both were stored, and both matched."""
    nfc = "\u00c9lectricit\u00e9 Registry"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfd != nfc and len(nfd) == len(nfc) + 2
    a_day, b_day = the_day(env, env.a), the_day(env, env.b)
    first = cert(env, env.a, nfc, "GO-77")
    assert first.status_code == 200, first.text
    r = cert(env, env.b, nfd, "GO-77")
    assert r.status_code == 409, r.text
    assert "already registered, by another organisation" in r.json()["detail"], r.text
    r = cert(env, env.a, nfd, "GO-77")
    assert r.status_code == 409, r.text
    assert f"already registered (id {first.json()['id']}, stored as {nfc}/GO-77)" \
        in r.json()["detail"], r.text
    # A's one certificate is matched once, by A; B matches nothing: 2,600 x 0.3 = 780.0.
    assert figures(report(env, env.a, a_day)) == ONE_CERTIFICATE
    assert figures(report(env, env.b, b_day)) == (0.0, 0.0, 780.0)
    # Stored composed however it was typed, the reference too.
    ref = "GO-\u00c91"
    made = cert(env, env.b, nfd, unicodedata.normalize("NFD", ref))
    assert made.status_code == 200, made.text
    assert (made.json()["issuer"], made.json()["certificate_ref"]) == (nfc, ref)
    assert cert(env, env.a, nfc, ref).status_code == 409
    assert sql(env, "SELECT organisation_id, issuer, certificate_ref FROM "
                    "granular_certificates ORDER BY id") == [
        (env.a_id, nfc, "GO-77"), (env.b_id, nfc, ref)]


@pytest.mark.parametrize("issuer,ref,blamed", [
    ("", "GC-1", "issuer must not be blank"),
    ("   ", "GC-1", "issuer must not be blank"),
    ("EnergyTagCo", "\t", "certificate_ref must not be blank"),
    ("EnergyTagCo", "GC-\u200b1", "certificate_ref 'GC-\\u200b1' holds a character"),
    ("EnergyTagCo", "GC\u00a01", "certificate_ref 'GC\\xa01' holds a character"),
    ("Energy\x00TagCo", "GC-1", "issuer 'Energy\\x00TagCo' holds a character"),
])
def test_a_blank_or_unprintable_identity_is_refused(env, issuer, ref, blamed):
    r = cert(env, env.a, issuer, ref)
    assert r.status_code == 400, r.text
    assert blamed in r.json()["detail"], r.text
    assert sql(env, "SELECT COUNT(*) FROM granular_certificates") == [(0,)]


def test_the_database_refuses_an_issuer_in_another_letter_case(env):
    from sqlalchemy.exc import IntegrityError
    from app.models import GranularCertificate
    row = dict(production_start=H[0], production_end=H[1], kwh=1.0, grid_region="GB")
    with env.Session() as s:
        s.add(GranularCertificate(organisation_id=env.a_id, issuer="EnergyTagCo",
                                  certificate_ref="GC-1", **row))
        s.commit()
        s.add(GranularCertificate(organisation_id=env.b_id, issuer="ENERGYTAGCO",
                                  certificate_ref="GC-1", **row))
        try:
            s.commit()
            refused = None
        except IntegrityError as exc:
            refused = str(exc.orig)
            s.rollback()
    assert refused == "UNIQUE constraint failed: index 'uq_gc_issuer_lower_ref'", refused


# --- H6, H10: regions as the matcher reads them ----------------------------------------

def test_one_region_hour_rate_is_one_row_whatever_the_region_spelling(env):
    d1 = the_day(env, env.a)
    assert cert(env, env.a).status_code == 200
    # Published again for hour 00 at a residual of 0.9, under any spelling of GB, it
    # would price hour 00's unmatched 200 kWh at 0.9: 750.0 + 200 x 0.6 = 870.0 kg.
    for spelling in ("gb", " GB", "Gb ", "gb\t"):
        r = rate(env, spelling, H[0], 0.9)
        assert r.status_code == 409, (spelling, r.text)
        assert "'GB'" in r.json()["detail"] and "publish a new version" in r.json()["detail"]
    assert sql(env, "SELECT COUNT(*), MIN(grid_region), MAX(grid_region) FROM "
                    "hourly_grid_intensities") == [(24, "GB", "GB")]
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    # Stored as read: a region first published as ' de ' is DE.
    assert rate(env, " de ", H[0], 0.5).json()["grid_region"] == "DE"


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_a_blank_region_is_refused_by_every_writer(env, blank):
    the_day(env, env.a)
    r = cert(env, env.a, region=blank)
    assert r.status_code == 400 and "grid_region must not be blank" in r.text, r.text
    r = rate(env, blank, H[0], 0.5)
    assert r.status_code == 400 and "grid_region must not be blank" in r.text, r.text
    for frm, to, name in ((blank, "GB", "from_region"), ("GB", blank, "to_region")):
        r = env.client.post("/hourly/deliverability_links", headers=env.a,
                            params={"from_region": frm, "to_region": to,
                                    "basis": "interconnector"})
        assert r.status_code == 400 and f"{name} must not be blank" in r.text, r.text
    assert sql(env, "SELECT (SELECT COUNT(*) FROM granular_certificates), (SELECT COUNT(*) "
                    "FROM deliverability_links)") == [(0, 0)]


# --- H9: one deliverability link per pair ----------------------------------------------

def test_a_deliverability_pair_is_declared_once_whatever_its_spelling(env):
    def link(hdr, frm, to, basis="interconnector"):
        return env.client.post("/hourly/deliverability_links", headers=hdr, params={
            "from_region": frm, "to_region": to, "basis": basis})
    first = link(env.a, " fr", "gb ")
    assert first.status_code == 200, first.text
    assert (first.json()["from_region"], first.json()["to_region"]) == ("FR", "GB")
    for frm, to, basis in (("FR", "GB", "interconnector"), ("fr", "GB", "single_bidding_zone"),
                           ("FR\t", " gb", "interconnector")):
        r = link(env.a, frm, to, basis)
        assert r.status_code == 409, (frm, to, r.text)
        assert f"already declared (id {first.json()['id']}, basis 'interconnector')" \
            in r.json()["detail"], r.text
    assert "implicitly" in link(env.a, "gb", "GB ").json()["detail"]
    assert link(env.b, "FR", "GB").status_code == 200       # another organisation's own
    assert sql(env, "SELECT organisation_id, from_region, to_region FROM deliverability_links "
                    "ORDER BY id") == [(env.a_id, "FR", "GB"), (env.b_id, "FR", "GB")]


# --- H4: retired against a period it belongs to ----------------------------------------

def test_a_certificate_is_retired_only_against_a_period_its_production_falls_in(env):
    d1 = the_day(env, env.a)
    cid = cert(env, env.a).json()["id"]               # produced 2027-01-01 00:00 to 01:00
    fy2026 = period(env, env.a, "FY2026", "2026-01-01", "2026-12-31")
    # 2026-12-31's hours end at 2027-01-01T00:00, where the certificate's window begins.
    eve = period(env, env.a, "Eve", "2026-12-31", "2026-12-31")
    with env.Session() as s:
        undated = ReportingPeriod(organisation_id=env.a_id, label="undated")
        s.add(undated); s.commit()
        undated = undated.id

    def retire(cid_, pid):
        return env.client.post(f"/hourly/certificates/{cid_}/retire", headers=env.a,
                               params={"reporting_period_id": pid})
    for pid, said in ((fy2026, "outside reporting period"), (eve, "outside reporting period"),
                      (undated, "has no usable start_date and end_date")):
        r = retire(cid, pid)
        assert r.status_code == 409, (pid, r.text)
        assert said in r.json()["detail"], r.text
    assert sql(env, "SELECT retired_for_period_id, retired_at FROM granular_certificates") \
        == [(None, None)]
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    # Its own period: retired, and again is the same answer.
    done = retire(cid, d1)
    assert done.status_code == 200 and done.json()["retired_for_period_id"] == d1, done.text
    again = retire(cid, d1)
    assert again.status_code == 200 and again.json() == done.json()
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    # The control: a window across midnight belongs to both days, so Eve may take it.
    late = cert(env, env.a, ref="GC-0002", start="2026-12-31T23:30:00",
                end="2027-01-01T00:30:00", kwh=10.0).json()["id"]
    assert retire(late, eve).status_code == 200


# --- bounds on what the report sums and multiplies ---------------------------------------

def test_a_window_longer_than_a_day_is_refused_and_its_remedy_is_accepted(env):
    r = cert(env, env.a, start=H[0], end="2027-01-02T01:00:00")         # 25 hours
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "the production window is 25 hours" in detail and "at most 24" in detail
    assert "POST /market_instruments with instrument_type=rec" in detail
    # The remedy, as it says, is a request the API takes.
    made = env.client.post("/market_instruments", headers=env.a, params={
        "instrument_type": "rec", "start_date": "2027-01-01", "end_date": "2027-12-31",
        "coverage_kwh": 2400.0, "kg_co2e_per_kwh": 0.0})
    assert made.status_code == 200, made.text
    assert cert(env, env.a, start=H[0], end=H[24]).status_code == 200    # 24 hours exactly


def test_kwh_and_kg_per_kwh_are_bounded_by_physical_limits(env):
    # Three Gorges, 22,500 MW: 22,500,000 kWh in an hour, 5,625,000 in a quarter hour.
    assert cert(env, env.a, ref="ok-1h", kwh=22_500_000).status_code == 200
    r = cert(env, env.a, ref="over-1h", kwh=22_500_001)
    assert r.status_code == 400 and "at most 22,500,000 for a 1-hour window" in r.text
    r = cert(env, env.a, ref="over-15m", end="2027-01-01T00:15:00", kwh=5_625_001)
    assert r.status_code == 400 and "at most 5,625,000 for a 0.25-hour window" in r.text
    assert cert(env, env.a, ref="ok-15m", end="2027-01-01T00:15:00",
                kwh=5_625_000).status_code == 200
    assert cert(env, env.a, ref="ok-kg", kg_co2e_per_kwh=10.0).status_code == 200
    for v in (10.5, 1e308):
        r = cert(env, env.a, ref=f"kg-{v}", kg_co2e_per_kwh=v)
        assert r.status_code == 400 and "must be at most 10 kg CO2e/kWh" in r.text, r.text
        r = rate(env, "GB", H[0], v)
        assert r.status_code == 400 and "kg_co2e_per_kwh_residual must be at most 10" \
            in r.text, r.text
    assert rate(env, "GB", H[1], 10.0, average=10.0).status_code == 200
    assert sql(env, "SELECT certificate_ref FROM granular_certificates ORDER BY id") == [
        ("ok-1h",), ("ok-15m",), ("ok-kg",)]


def test_load_rows_that_would_sum_past_the_floats_are_refused_and_the_report_answers(env):
    d1 = period(env, env.a, "D1", "2027-01-01", "2027-01-01")
    rows = ("hour_start,kwh,grid_region,metering_point\n"
            f"{H[0]},1.5e308,GB,M1\n{H[0]},1.5e308,GB,M2\n{H[1]},22500001,GB,M1\n"
            f"{H[1]},22500000,GB,M2\n")
    r = env.client.post("/hourly/loads", headers=env.a,
                        files={"file": ("l.csv", io.BytesIO(rows.encode()), "text/csv")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["accepted"], body["rejected"]) == (1, 3), body
    assert {x["reason"] for x in body["rejections"]} == {
        "kwh must be at most 22,500,000 in one hour, the output of the largest power "
        "station there is"}
    # Two rows of 1.5e308 summed to inf, and the report answered 500. Now it reads the
    # one row stored: 22,500,000 kWh in hour 01, nothing matched.
    assert report(env, env.a, d1)["cfe"]["total_load_kwh"] == 22_500_000.0


# --- H7: a certificate registered in error is withdrawn, with a record ----------------

def test_an_unretired_certificate_is_withdrawn_and_the_record_kept(env):
    d1 = the_day(env, env.a)
    cid = cert(env, env.a, technology="wind").json()["id"]
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    url = f"/hourly/certificates/{cid}/withdraw"
    r = env.client.post(url, headers=env.a, params={"reason": "typo"})
    assert r.status_code == 400 and "moved to the request body" in r.text, r.text
    r = env.client.post(url, headers=env.a)
    assert r.status_code == 422 and "carrying: reason" in r.text, r.text
    r = env.client.post(url, headers=env.a, json={"reason": "  "})
    assert r.status_code == 400 and "reason is required" in r.text, r.text
    assert env.client.post(url, headers=env.b, json={"reason": "x"}).status_code == 404

    why = "Registered with the wrong production window."
    r = env.client.post(url, headers=env.a, json={"reason": why})
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["certificate_ref"]) == (cid, "GC-0001")
    assert env.client.get("/hourly/certificates", headers=env.a).json()["items"] == []
    # Nothing matched now: all 2,600 kWh at the residual, 2,600 x 0.3 = 780.0 kg.
    assert figures(report(env, env.a, d1)) == (0.0, 0.0, 780.0)
    (record,) = env.client.get("/hourly/certificate_withdrawals",
                               headers=env.a).json()["items"]
    assert {k: record[k] for k in (
        "certificate_id", "issuer", "certificate_ref", "production_start",
        "production_end", "kwh", "technology", "grid_region", "reason", "actor",
        "retired_for_period_id")} == {
        "certificate_id": cid, "issuer": "EnergyTagCo", "certificate_ref": "GC-0001",
        "production_start": H[0], "production_end": H[1], "kwh": 100.0,
        "technology": "wind", "grid_region": "GB", "reason": why, "actor": "org_key",
        "retired_for_period_id": None}
    assert record["withdrawn_at"] and record["registered_at"]
    assert env.client.get("/hourly/certificate_withdrawals",
                          headers=env.b).json()["items"] == []
    assert env.client.post(url, headers=env.a, json={"reason": why}).status_code == 404
    # Its identity is free for the correct registration.
    again = cert(env, env.a)
    assert again.status_code == 200, again.text
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE


def test_a_retired_certificate_is_not_withdrawn(env):
    d1 = the_day(env, env.a)
    cid = cert(env, env.a).json()["id"]
    assert env.client.post(f"/hourly/certificates/{cid}/retire", headers=env.a,
                           params={"reporting_period_id": d1}).status_code == 200
    r = env.client.post(f"/hourly/certificates/{cid}/withdraw", headers=env.a,
                        json={"reason": "Changed our mind."})
    assert r.status_code == 409, r.text
    assert f"retired against period {d1}" in r.json()["detail"]
    assert sql(env, "SELECT id, retired_for_period_id FROM granular_certificates") == [
        (cid, d1)]
    assert sql(env, "SELECT COUNT(*) FROM granular_certificate_withdrawals") == [(0,)]
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE


def test_the_remedy_a_duplicate_is_given_is_one_the_api_accepts(env):
    d1 = the_day(env, env.a)
    cid = cert(env, env.a).json()["id"]
    r = cert(env, env.a, "energytagco", "GC-0001", kwh=90.0)
    assert r.status_code == 409, r.text
    assert f"withdraw it (POST /hourly/certificates/{cid}/withdraw)" in r.json()["detail"]
    # Followed as printed: withdrawn, and the corrected registration is the one counted.
    assert env.client.post(f"/hourly/certificates/{cid}/withdraw", headers=env.a,
                           json={"reason": "Registered with the wrong kWh."}).status_code \
        == 200
    fixed = cert(env, env.a, "energytagco", "GC-0001", kwh=90.0)
    assert fixed.status_code == 200, fixed.text
    # 90 of hour 00's 300 kWh matched: CFE 90 / 2,600 = 3.4615%, and the other 2,510 kWh
    # at the residual, 2,510 x 0.3 = 753.0 kg.
    assert figures(report(env, env.a, d1)) == (90.0, 3.4615, 753.0)
    # Retired, it is a claim made, and its withdrawal is refused: a duplicate of it is
    # not sent there.
    assert env.client.post(f"/hourly/certificates/{fixed.json()['id']}/retire",
                           headers=env.a, params={"reporting_period_id": d1}).status_code \
        == 200
    r = cert(env, env.a)
    assert r.status_code == 409, r.text
    assert "/withdraw" not in r.json()["detail"], r.text
    assert f"It is retired against period {d1}" in r.json()["detail"], r.text
