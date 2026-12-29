"""A write that names another organisation's record answers 404 before it writes anything,
exactly as it answers an id that exists nowhere.

`POST /calculate/run` answered another tenant's `reporting_period_id` with 400, where a
read of the same id is 404. `POST /removals` checked none of the three ids it stores:
another tenant's `reporting_period_id` or `reverses_record_id` was a 200 that wrote a row
naming it, while an id that exists nowhere was a 500 from the foreign key, so the answer
told the caller which ids exist for someone else; and any `entity_id` at all was stored.

The routes are WALKED from the application itself (tests/write_inputs_util.py): every
POST, PUT, PATCH and DELETE input named as an id, in the path, the query string or the
body at any depth, has a case in `ROUTES` or a reason in `NOT_RECORD_IDS`, and every write
whose body the OpenAPI document does not describe has a reason in `RAW_BODIES`. A write
added tomorrow that takes an id fails `test_every_id_a_write_takes_is_walked` until it is
given one; tests/test_write_walk_sees_every_input.py adds such writes to the app to
show it. The POSTs that only read (`main._READ_ONLY_POST_ROUTES`, which
tests/test_read_only_posts.py checks at the database) are reads, and their run ids are
tests/test_tenant_id_reads_404.py's.

Every case is asked three ways, on a database the migration chain built, behind the
engine the app builds:
  * tenant A's id, with tenant B's key: 404, and nothing written;
  * an id that exists nowhere, with B's key: the same answer, but for the id it names;
  * B's own id (the positive control): answered, and something written, so each 404 is
    about tenancy and the snapshot that says "nothing written" is one that sees a write.
The ids services.tenant_ids checks are asked once more, past the widest key SQLite holds.
"""
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from app.models import ActivityRecord, EmissionFactor, PactClient, PactOutboundEvent
from app.services.secret_box import KEY_ENV_VAR
from tests.test_pact_host import _doc
from tests.write_inputs_util import (body_names, documented_inputs, get, is_id, put,
                                     unseen_bodies)

ROOT = Path(__file__).resolve().parents[1]
MISSING_INT, MISSING_STR = 10 ** 9, "pact-client-that-exists-nowhere"
CSV = (b"date,category,subcategory,description,quantity,unit,geo\n"
       b"2025-01-15,electricity,,Head office,1000,kWh,GB\n"
       b"2025-02-15,electricity,,Depot,500,kWh,GB\n"
       b"2025-02-15,electricity,,Depot,500,kWh,GB\n"      # a duplicate: one screening finding
       b"2025-03-15,polypropylene,,Resin,100,kg,DE\n")     # bound to a PACT factor (kg)
LOADS = b"hour_start,kwh,grid_region,metering_point\n2025-01-01T00:00:00,1.5,GB,M1\n"
REMOVAL = {"removal_category": "technological", "method": "dac", "scope": "1",
           "quantity_tco2e": 1.0, "quantification_method": "metered"}
NOTE = "Investigated against the supplier invoice and confirmed."


# --- what every write that takes an id is asked with --------------------------------------
# (METHOD, path template) -> t -> (inputs, body). `inputs` holds the path and query values,
# so each id input under test is a key in it, or in `body`; the values are tenant t's own.

ROUTES = {
    ("POST", "/users/{user_id}/status"): lambda t: ({"user_id": t.user,
                                                     "status": "suspended"}, None),
    ("POST", "/tokens"): lambda t: ({"user_id": t.user, "scopes": "read"}, {"label": "ci"}),
    ("POST", "/tokens/{token_id}/revoke"): lambda t: ({"token_id": t.token}, None),
    ("POST", "/mappings/{activity_id}/approve"): lambda t: ({"activity_id": t.activity},
                                                            None),
    ("POST", "/mappings/{activity_id}/override"): lambda t: (
        {"activity_id": t.activity, "factor_id": t.factor}, None),
    ("POST", "/reporting_periods/{period_id}/freeze"): lambda t: ({"period_id": t.period},
                                                                  None),
    ("POST", "/calculate/run"): lambda t: ({"reporting_period_id": t.period}, None),
    ("POST", "/lca/assessments/{assessment_id}/items"): lambda t: (
        {"assessment_id": t.assessment, "factor_id": t.factor, "stage": "cradle-to-gate",
         "quantity": 1, "unit": "kg"}, {"description": "Resin"}),
    ("POST", "/removals"): lambda t: (
        {**REMOVAL, "record_kind": "reversal", "reporting_period_id": t.period,
         "entity_id": t.entity, "reverses_record_id": t.removal}, None),
    ("POST", "/removals/carry"): lambda t: (
        {"from_reporting_period_id": t.filed_period, "reporting_period_id": t.period}, None),
    ("POST", "/activities/coverage_window"): lambda t: (
        {"activity_ids": str(t.activity), "coverage_start": "2025-01-01",
         "coverage_end": "2025-01-31"}, None),
    ("POST", "/activities/entity"): lambda t: (
        {"entity_id": t.entity, "from_entity_id": t.holder, "activity_ids": str(t.activity),
         "category": "electricity"}, None),
    ("POST", "/activities/scope"): lambda t: ({"activity_ids": str(t.activity),
                                               "scope": "2"}, None),
    ("POST", "/activities/ghgp-categories"): lambda t: ({"activity_ids": str(t.activity),
                                                         "ghgp_category": 6}, None),
    ("POST", "/scope3/declarations"): lambda t: (
        {"reporting_period_id": t.period, "category": 1, "status": "included"},
        {"method_description": "Spend-based, from the FY2025 purchase ledger."}),
    ("POST", "/nature/sites/{site_id}/impacts"): lambda t: (
        {"site_id": t.site, "kind": "impact", "driver": "freshwater_use"}, None),
    ("POST", "/assurance/engagements"): lambda t: (
        {"run_id": t.run, "standard": "ISO_14064_3", "level": "limited"}, None),
    ("POST", "/assurance/engagements/{engagement_id}/findings"): lambda t: (
        {"engagement_id": t.engagement, "line_item_id": t.line_item, "severity": "minor"},
        {"description": "This line has no invoice behind it."}),
    ("POST", "/assurance/findings/{finding_id}/resolve"): lambda t: (
        {"finding_id": t.finding}, {"resolution_note": NOTE}),
    ("POST", "/assurance/engagements/{engagement_id}/conclude"): lambda t: (
        {"engagement_id": t.engagement, "opinion": "qualified"}, None),
    ("POST", "/assurance/engagements/{engagement_id}/grant_access"): lambda t: (
        {"engagement_id": t.engagement}, None),
    ("POST", "/assurance/engagements/{engagement_id}/revoke_access"): lambda t: (
        {"engagement_id": t.engagement}, None),
    ("POST", "/crosswalks/own/{crosswalk_id}/mappings"): lambda t: (
        {"crosswalk_id": t.crosswalk}, [{"from_code": "6100", "to_code": "44121600"}]),
    ("POST", "/crosswalks/own/{crosswalk_id}/retire"): lambda t: (
        {"crosswalk_id": t.crosswalk}, {"reason": "Superseded by the FY2026 chart."}),
    ("POST", "/activities/crosswalk_chain"): lambda t: (
        {"activity_ids": str(t.activity)},
        [{"from_scheme": "CHART_OF_ACCOUNTS", "from_code": "6100", "to_scheme": "UNSPSC"}]),
    ("POST", "/pact/clients/{client_id}/revoke"): lambda t: ({"client_id": t.client}, None),
    ("PUT", "/pact/clients/{client_id}/recipient"): lambda t: (
        {"client_id": t.client},
        {"events_url": "https://partner.example/3/events",
         "token_url": "https://partner.example/auth/token",
         "recipient_client_id": "issued-to-us", "recipient_client_secret": "s3cret"}),
    ("POST", "/pact/outbox/{outbound_id}/requeue"): lambda t: ({"outbound_id": t.outbound},
                                                               None),
    ("POST", "/activities/series_key"): lambda t: ({"activity_ids": str(t.activity),
                                                    "series_key": "head-office"}, None),
    ("POST", "/activities/findings/{finding_id}/dispose"): lambda t: (
        {"finding_id": t.screen_finding, "status": "accepted",
         "reason_code": "genuine_operational_change"}, {"note": NOTE}),
    ("POST", "/pact/footprints/{footprint_id}/materialise"): lambda t: (
        {"footprint_id": t.footprint}, None),
    ("POST", "/pact/factors/{factor_id}/bind"): lambda t: (
        {"factor_id": t.factor, "activity_ids": str(t.kg_activity)}, None),
    ("POST", "/hourly/certificates/{certificate_id}/retire"): lambda t: (
        {"certificate_id": t.certificate, "reporting_period_id": t.period}, None),
    ("POST", "/hourly/certificates/{certificate_id}/withdraw"): lambda t: (
        {"certificate_id": t.certificate}, {"reason": "Registered with the wrong window."}),
    ("POST", "/hourly/meters"): lambda t: ({"metering_point": "M2", "entity_id": t.entity},
                                           None),
    ("POST", "/hourly/meters/{meter_id}/retire"): lambda t: (
        {"meter_id": t.meter, "active_to": "2025-12-31"}, None),
    ("POST", "/hourly/meters/{meter_id}/correct"): lambda t: (
        {"meter_id": t.meter}, {"reason": "Registered against the wrong entity.",
                                "entity_id": t.entity}),
    ("POST", "/hourly/meters/{meter_id}/withdraw"): lambda t: (
        {"meter_id": t.meter}, {"reason": "It was never this organisation's meter."}),
    ("POST", "/targets"): lambda t: (
        {"base_run_id": t.run, "name": "SBTi near term", "target_type": "near_term",
         "base_year": 2025, "target_year": 2030, "target_reduction_pct": 0.42}, None),
    ("POST", "/credits/{credit_id}/retire"): lambda t: ({"credit_id": t.credit,
                                                         "run_id": t.run}, None),
    ("POST", "/credits/{credit_id}/void"): lambda t: (
        {"credit_id": t.credit}, {"reason": "The serial was typed from another holding."}),
    ("POST", "/removals/{removal_id}/void"): lambda t: (
        {"removal_id": t.removal}, {"reason": "Entered twice from the same meter export."}),
    ("POST", "/activities/{activity_id}/void"): lambda t: (
        {"activity_id": t.activity}, {"reason": "The quantity was typed ten times over."}),
    ("POST", "/entities/{entity_id}/correct"): lambda t: (
        {"entity_id": t.entity}, {"reason": "The register shows 30%.", "equity_share_pct": 30}),
    ("POST", "/entities/{entity_id}/withdraw"): lambda t: (
        {"entity_id": t.entity}, {"reason": "The shareholding was never bought."}),
    ("DELETE", "/activities/{activity_id}"): lambda t: ({"activity_id": t.activity}, None),
    ("DELETE", "/hourly/loads/{load_id}"): lambda t: ({"load_id": t.load}, None),
}

# Inputs named like an id that name no record of this API's, or no tenant's.
NOT_RECORD_IDS = {
    ("POST", "/credits", "project_id"):
        "the carbon registry's project identifier, text from the credit, not a record here",
    ("POST", "/hourly/certificates", "production_device_id"):
        "the certificate registry's device identifier, text from the certificate",
    ("PUT", "/pact/clients/{client_id}/recipient", "recipient_client_id"):
        "the credential the PARTNER issued to this tenant, not a record here",
    ("POST", "/crosswalks/{crosswalk_id}/mappings", "crosswalk_id"):
        "the platform operator's route (X-Admin-Key): it has no tenant to be foreign to, and "
        "a tenant's own table is 404 there (test_tenant_crosswalks.py, the platform row "
        "endpoint test)",
}


# Writes that read a body the OpenAPI document does not describe, so no walk can see into
# it: what each body carries, read from its handler, and why it names no record here.
RAW_BODIES = {
    ("POST", "/crosswalks/{crosswalk_id}/mappings"):
        "the platform operator's concordance rows (X-Admin-Key): codes, not records",
    ("POST", "/crosswalks/own/{crosswalk_id}/mappings"):
        "rows of from_code, to_code, partial and note (crosswalk_tenant.ROW_KEYS, any other "
        "key refused): codes, not records; the table is the path's crosswalk_id",
    ("POST", "/activities/crosswalk_chain"):
        "hops of scheme, code, table_version and factor_source (crosswalk_chain.HOP_*_KEYS), "
        "the only keys any reader takes: codes, not records, resolved against the tables "
        "this organisation may read. Any other key, an id included, is refused (400) before "
        "anything is written, and one stored before that refusal is never read; the "
        "activities are the query's activity_ids",
    ("POST", "/pact/footprints/import"):
        "a supplier's PACT ProductFootprint: its id, precedingPfIds, companyIds and "
        "productIds are PACT identifiers, and the footprints it supersedes are looked for "
        "among this organisation's own only (pact_store)",
    ("POST", "/3/events"):
        "a PACT partner's CloudEvent, under the partner's bearer token and no X-API-Key: its "
        "ids are PACT identifiers, answered from that token's own tenant's footprints",
    ("POST", "/auth/token"):
        "the OAuth2 client-credentials form: its client_id is the credential presented",
}


def _cases():
    """(METHOD, path, name) for every id input a ROUTES request carries, at any depth."""
    out = []
    for (method, path), build in ROUTES.items():
        inputs, body = build(_Probe())
        out += [(method, path, n) for n in list(inputs) + body_names(body)
                if is_id(n) and (method, path, n) not in NOT_RECORD_IDS]
    return out


class _Probe:
    """Answers every attribute with its name, so a builder can be read without a tenant."""
    def __getattr__(self, name):
        return name


# --- the database ---------------------------------------------------------------------------

@contextmanager
def _api(path):
    """The app over the SQLite file at `path`, behind the engine factory the app uses."""
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield TestClient(main_mod.app, raise_server_exceptions=False), Session
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()


def _snapshot(path):
    """Every row of every table, so "nothing was written" is asked of the whole database."""
    with closing(sqlite3.connect(path)) as c:
        tables = [r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {t: sorted(map(repr, c.execute(f'SELECT * FROM "{t}"'))) for t in tables}


def _seed(c, Session, name):
    t = SimpleNamespace()
    made = c.post("/organisations", params={"name": name}).json()
    t.hdr, t.org_id = {"X-API-Key": made["api_key"]}, made["id"]

    def post(path, params=None, **kw):
        r = c.post(path, headers=t.hdr, params=params, **kw)
        assert r.status_code == 200, (path, r.text)
        return r.json()
    t.user = post("/users", json={"email": f"member@{name.lower()}.test"})["id"]
    t.token = post("/tokens", json={"label": "ci"})["id"]
    post("/activities/upload_csv", files={"file": ("a.csv", io.BytesIO(CSV), "text/csv")})
    acts = c.get("/activities", headers=t.hdr).json()["items"]
    t.activity = next(a["id"] for a in acts if a["description"] == "Head office")
    t.kg_activity = next(a["id"] for a in acts if a["unit"] == "kg")
    t.holder = post("/entities", params={"name": "Holder", "operational_control": True,
                                         "accounting_category": "subsidiary"})["id"]
    post("/activities/entity", params={"entity_id": t.holder, "category": "electricity"})
    t.period = post("/reporting_periods", params={"label": "FY2025", "start_date": "2025-01-01",
                                                  "end_date": "2025-12-31"})["id"]
    t.filed_period = post("/reporting_periods", params={       # a filed year t.period restates
        "label": "FY2025 as filed", "start_date": "2025-01-01", "end_date": "2025-12-31"})["id"]
    post("/removals", params={**REMOVAL, "reporting_period_id": t.filed_period})
    post(f"/reporting_periods/{t.filed_period}/freeze")
    t.run = post("/calculate/run", params={"reporting_period_id": t.period})["run"]["id"]
    t.line_item = c.get(f"/runs/{t.run}/lineage",
                        headers=t.hdr).json()["line_items"][0]["id"]
    t.entity = post("/entities", params={"name": "Subsidiary", "operational_control": True,
                                         "accounting_category": "subsidiary"})["id"]
    t.assessment = post("/lca/assessments", params={"name": "PP", "standard": "iso_14067",
                                                    "functional_unit": "1 kg"})["id"]
    t.site = post("/nature/sites", params={"name": "Mill"})["id"]
    t.engagement = post("/assurance/engagements", params={
        "run_id": t.run, "standard": "ISO_14064_3", "level": "limited"})["id"]
    t.finding = post(f"/assurance/engagements/{t.engagement}/findings",
                     params={"severity": "minor"}, json={"description": "No invoice."})["id"]
    post(f"/assurance/engagements/{t.engagement}/grant_access")
    t.crosswalk = post("/crosswalks/own", params={
        "from_scheme": "CHART_OF_ACCOUNTS", "to_scheme": "UNSPSC", "table_version": "fy25"},
        json={"source": "Finance team"})["id"]
    t.client = post("/pact/clients", json={"partner_name": "BuyerCo"})["client_id"]
    post("/activities/screen")
    t.screen_finding = c.get("/activities/findings",
                             headers=t.hdr).json()["findings"][0]["id"]
    held = post("/pact/footprints/import", json=_doc())["id"]
    t.factor = post(f"/pact/footprints/{held}/materialise")["factor_id"]
    t.footprint = post("/pact/footprints/import", json=_doc())["id"]   # not materialised
    t.certificate = post("/hourly/certificates", params={
        "issuer": "EnergyTag", "certificate_ref": f"GC-{name}", "kwh": 10, "grid_region": "GB",
        "production_start": "2025-01-01T00:00:00", "production_end": "2025-01-01T01:00:00"})["id"]
    t.meter = post("/hourly/meters", params={"metering_point": "M1"})["id"]
    post("/hourly/loads", files={"file": ("l.csv", io.BytesIO(LOADS), "text/csv")})
    t.load = c.get("/hourly/loads", headers=t.hdr).json()["items"][0]["id"]
    t.credit = post("/credits", params={"registry": "Verra", "quantity_tco2e": 1.0,
                                        "credit_type": "removal",
                                        "serial_number": f"VCS-{name}"})["id"]
    t.removal = post("/removals", params=REMOVAL)["id"]
    with Session() as s:                    # states no single request of the API produces
        a = s.get(ActivityRecord, t.activity)
        a.mapping_status, a.suggested_factor_id = "needs_review", a.factor_id
        pk = s.query(PactClient).filter(PactClient.client_id == t.client).one().id
        ev = PactOutboundEvent(organisation_id=t.org_id, pact_client_id=pk, payload="{}",
                               event_id=str(uuid.uuid4()), event_type="x", status="failed",
                               created_at="2026-01-01T00:00:00Z")
        s.add(ev)
        s.commit()
        t.outbound = ev.id
    return t


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """Two tenants, each holding one of every record a write can name, on the schema the
    migration chain builds."""
    path = tmp_path_factory.mktemp("tenant_ids_on_writes") / "seeded.db"
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT,
                          env={**os.environ, "DATABASE_URL": f"sqlite:///{path}",
                               "PYTHONPATH": str(ROOT)},
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    with _api(path) as (c, Session):
        with Session() as s:
            s.add(EmissionFactor(source="TEST", version="1", geography="GB", year=2025,
                                 category="electricity", subcategory="", unit="kWh",
                                 gwp_set="AR6", value=0.17))
            s.commit()
        a, b = _seed(c, Session, "Alpha"), _seed(c, Session, "Bravo")
    return path, a, b


@pytest.fixture
def env(seeded, tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, Fernet.generate_key().decode())
    template, a, b = seeded

    @contextmanager
    def fresh():
        path = tmp_path / f"{uuid.uuid4().hex}.db"
        shutil.copy(template, path)
        with _api(path) as (c, _):
            yield c, path
    return SimpleNamespace(a=a, b=b, fresh=fresh)


def _ask(c, method, path, param, value, t):
    """Tenant t's own request to (method, path), with `param` set to `value`."""
    inputs, body = ROUTES[(method, path)](t)
    if param in inputs:
        inputs = {**inputs, param: value}
    elif param is not None:
        body = put(body, param, value)
    names = set(re.findall(r"{(\w+)}", path))
    url = path.format(**{n: inputs[n] for n in names})
    query = {k: v for k, v in inputs.items() if k not in names}
    return c.request(method, url, params=query, json=body, headers=t.hdr)


def _value(method, path, param, t):
    inputs, body = ROUTES[(method, path)](t)
    return inputs[param] if param in inputs else get(body, param)


def _same(foreign, missing, fv, mv):
    """The two answers, alike once the one id each names is written as ID: a refusal of
    explicit `activity_ids` lists the ids it refuses, as [5]."""
    def norm(text, v):
        return text.replace(f"[{v}]", "[ID]").replace(json.dumps(str(v)), '"ID"')
    return (foreign.status_code == missing.status_code
            and norm(foreign.text, fv) == norm(missing.text, mv))


# --- the tests ------------------------------------------------------------------------------

def test_every_id_a_write_takes_is_walked():
    cases = _cases()
    assert len(cases) == len(set(cases)), "a case is listed twice"
    assert not set(cases) & set(NOT_RECORD_IDS), "a case is also listed as an exception"
    found = {i for i in documented_inputs() if is_id(i[2])}
    assert set(cases) | set(NOT_RECORD_IDS) == found, (
        "not walked: " + repr(sorted(found - set(cases) - set(NOT_RECORD_IDS)))
        + " | stale: " + repr(sorted((set(cases) | set(NOT_RECORD_IDS)) - found)))
    unseen = unseen_bodies()
    assert unseen == set(RAW_BODIES), (
        "a body no walk can see: " + repr(sorted(unseen - set(RAW_BODIES)))
        + " | stale: " + repr(sorted(set(RAW_BODIES) - unseen)))
    # The guard on the guard: an enumeration that found nothing would pass the rest unasked.
    for must in (("POST", "/calculate/run", "reporting_period_id"),
                 ("POST", "/removals", "entity_id"),
                 ("POST", "/hourly/meters/{meter_id}/correct", "entity_id"),
                 ("DELETE", "/activities/{activity_id}", "activity_id")):
        assert must in found, must
    assert len(found) >= 45, sorted(found)


def test_another_tenants_id_is_404_like_a_missing_one_and_nothing_is_written(env):
    failures = []
    with env.fresh() as (c, path):
        for method, path_t, param in _cases():
            fv = _value(method, path_t, param, env.a)
            mv = MISSING_STR if isinstance(fv, str) and not fv.isdigit() else MISSING_INT
            mv = str(mv) if isinstance(fv, str) else mv
            before = _snapshot(path)
            foreign = _ask(c, method, path_t, param, fv, env.b)
            between = _snapshot(path)
            missing = _ask(c, method, path_t, param, mv, env.b)
            wrote_foreign, wrote_missing = between != before, _snapshot(path) != between
            if (foreign.status_code != 404 or not _same(foreign, missing, fv, mv)
                    or wrote_foreign or wrote_missing):
                failures.append(
                    f"{method} {path_t} [{param}]: foreign {foreign.status_code}"
                    f"{' WROTE' if wrote_foreign else ''} {foreign.text[:120]} | missing "
                    f"{missing.status_code}{' WROTE' if wrote_missing else ''} "
                    f"{missing.text[:80]}")
    assert failures == [], "\n".join(failures)


def test_an_id_past_the_widest_key_is_the_same_404(env):
    """2**63 exists nowhere, like any missing id, but asked of SQLite it is an overflow and
    a 500. For the ids services.tenant_ids checks it is the 404 another tenant's id gets."""
    failures = []
    with env.fresh() as (c, _):
        for case in (("POST", "/calculate/run", "reporting_period_id"),
                     ("POST", "/removals", "reporting_period_id"),
                     ("POST", "/removals", "entity_id"),
                     ("POST", "/removals", "reverses_record_id"),
                     ("POST", "/removals/{removal_id}/void", "removal_id"),
                     ("POST", "/credits/{credit_id}/void", "credit_id"),
                     ("POST", "/activities/{activity_id}/void", "activity_id"),
                     ("POST", "/credits/{credit_id}/retire", "credit_id"),
                     ("POST", "/credits/{credit_id}/retire", "run_id"),
                     ("POST", "/targets", "base_run_id")):
            fv = _value(*case, env.a)
            foreign, past = (_ask(c, *case, v, env.b) for v in (fv, 2 ** 63))
            if foreign.status_code != 404 or not _same(foreign, past, fv, 2 ** 63):
                failures.append(f"{case}: {past.status_code} {past.text[:100]}")
    assert failures == [], "\n".join(failures)


def test_each_write_takes_its_own_tenants_id(env):
    """The positive control: B's own ids, the same way, are answered and write, on a fresh
    copy each, so a 404 above is about tenancy and the snapshot can see a write."""
    failures = []
    for method, path_t in ROUTES:
        with env.fresh() as (c, path):
            before = _snapshot(path)
            r = _ask(c, method, path_t, None, None, env.b)
            if not 200 <= r.status_code < 300 or _snapshot(path) == before:
                failures.append(f"{method} {path_t}: {r.status_code} {r.text[:150]}")
    assert failures == [], "\n".join(failures)


def test_a_hop_key_no_reader_takes_is_never_read_and_its_reason_says_so(env):
    """RAW_BODIES says what POST /activities/crosswalk_chain does with a hop key no reader
    takes, asked here with keys naming tenant A's records, sent by B. Stored, such a key
    must be stored as sent and never read: B is answered exactly as for the chain without
    it, and B's next run freezes the same line. Refused, nothing is written. Either way the
    reason says which, so it is true of the declaration it sits beside."""
    plain = [{"from_scheme": "CHART_OF_ACCOUNTS", "from_code": "6100", "to_scheme": "UNSPSC"}]
    foreign = [{**plain[0], "activity_id": env.a.activity, "crosswalk_id": env.a.crosswalk,
                "table_id": env.a.crosswalk, "organisation_id": env.a.org_id}]
    seen = []
    for hops in (plain, foreign):
        with env.fresh() as (c, path):
            before = _snapshot(path)
            r = c.post("/activities/crosswalk_chain", headers=env.b.hdr, json=hops,
                       params={"activity_ids": str(env.b.activity)})
            wrote = _snapshot(path) != before
            with closing(sqlite3.connect(path)) as db:
                stored = db.execute("SELECT crosswalk_chain FROM activities WHERE id = ?",
                                    (env.b.activity,)).fetchone()[0]
            run = c.post("/calculate/run", headers=env.b.hdr).json()["run"]["id"]
            line = next(li["detail"]["crosswalk"] for li in c.get(
                f"/runs/{run}/lineage", headers=env.b.hdr).json()["line_items"]
                if li["activity"]["id"] == env.b.activity)
            seen.append((r, wrote, stored, line))
    (p, p_wrote, p_stored, p_line), (f, f_wrote, f_stored, f_line) = seen
    assert (p.status_code, p_wrote, json.loads(p_stored)) == (200, True, plain), p.text
    reason = RAW_BODIES[("POST", "/activities/crosswalk_chain")]
    if f.status_code == 400:
        assert (f_wrote, f_stored) == (False, None), f.text
        assert "refused" in reason, reason
    else:
        assert (f.status_code, f.json()) == (200, p.json()), f.text
        assert json.loads(f_stored) == foreign and f_line == p_line, (f_stored, f_line)
        assert "stored as sent and never read" in reason, reason
