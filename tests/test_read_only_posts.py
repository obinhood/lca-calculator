"""A POST that only READS is open to a read-only credential, and nothing else is.

The write gate in `current_principal` decides by HTTP METHOD, which is what lets one
check cover every route. But some routes read under POST, because what they read cannot
ride in a URL: the report forms whose narrative moved into a JSON body (and the export and
checklist forms beside them), a crosswalk chain given as a JSON array, and three
validators that take a document and store nothing. Gated by method, every auditor, firm
read token and member read token got 403 on all of them, so a read-only credential could
never obtain an SB 253 report naming its assurance provider, nor an ISO 14064-2 report
with the baseline justification it is blocked without.

The fix is an explicit allowlist of route TEMPLATES, pinned here: each must exist, be a
POST, sit behind the write gate, answer a read credential, and write nothing.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import ActivityRecord, ApiToken, EmissionFactor, Organisation, User
from app.services.calc import compute_co2e

H = "X-API-Key"

# The whole allowlist. A route joins it only when its handler cannot write; changing this
# set is a decision about what a read-only credential may do, so it is pinned.
EXPECTED = {
    "/reports/sb253", "/reports/iso_14064_2",
    "/export/{framework_key}", "/compliance/{framework_key}",
    "/crosswalks/chain",
    "/pact/validate", "/bills/validate", "/sbti_v2/scope2_conformance",
}

# Every read-only kind of credential: an auditor's read token, an auditor's token that
# claims WRITE (the role wins), a member's read token, and a firm's user-less read token.
READERS = ["auditor_read", "auditor_write_scope", "member_read", "firm_read"]


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    org = Organisation(name="Acme", api_key_hash=main_mod._hash_key("orgkey"))
    db.add(org); db.commit(); db.refresh(org)
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()

    def user(role):
        u = User(organisation_id=org.id, email=f"{role}@acme.test", role=role)
        db.add(u); db.commit(); db.refresh(u)
        return u.id

    auditor, member = user("auditor"), user("member")
    for secret, scopes, uid in (("auditor_read", "read", auditor),
                                ("auditor_write_scope", "write", auditor),
                                ("member_read", "read", member),
                                ("firm_read", "read", None)):
        db.add(ApiToken(organisation_id=org.id, user_id=uid, label=secret,
                        token_hash=main_mod._hash_key(secret), scopes=scopes,
                        expires_at=expires))
    db.commit()
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh", gwp_set="AR6",
                       value=0.2)
    db.add(f); db.commit(); db.refresh(f)
    a = ActivityRecord(organisation_id=org.id, date="2025-03-01", category="electricity",
                       subcategory="", description="", quantity=1000.0, unit="kWh",
                       geo="GB", factor_id=f.id, mapping_status="approved")
    db.add(a); db.commit()
    base = compute_co2e(db, org.id)
    a.quantity = 400.0
    db.commit()
    proj = compute_co2e(db, org.id)
    try:
        yield TestClient(main_mod.app), engine, _requests(base.id, proj.id)
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _requests(base_id, proj_id):
    """One valid request per allowlisted route: method, url, keyword arguments."""
    sb = {"run_id": proj_id, "assurance_level": "limited"}
    iso = {"baseline_run_id": base_id, "project_run_id": proj_id, "leakage_tco2e": 0}
    bill = {"registers": [{"register_id": "R1", "consumption": 6000.0, "unit": "kWh",
                           "read_quality": 0}],
            "total_consumption": 6000.0, "unit_rate": 0.25, "standing_charge": 0.5,
            "days": 31, "subtotal": 6000.0 * 0.25 + 0.5 * 31, "vat": 100.0,
            "total": 6000.0 * 0.25 + 0.5 * 31 + 100.0,
            "period_start": "2027-01-01", "period_end": "2027-01-31"}
    pact = {"id": "3893bb5d-da16-4dc1-9185-11d97476c254", "specVersion": "3.0.3",
            "created": "2027-02-01T10:00:00Z", "status": "Active",
            "companyName": "Acme Chemicals GmbH",
            "companyIds": ["urn:pact:company:customcode:buyer-assigned:acme"],
            "productDescription": "Polypropylene homopolymer",
            "productIds": ["urn:pact:product:customcode:buyer-assigned:PP-1234"],
            "productNameCompany": "AcmePP 1234",
            "pcf": {"declaredUnitOfMeasurement": "kilogram", "declaredUnitAmount": "10",
                    "productMassPerDeclaredUnit": "10",
                    "referencePeriodStart": "2026-01-01T00:00:00Z",
                    "referencePeriodEnd": "2027-01-01T00:00:00Z",
                    "pcfExcludingBiogenicUptake": "42.0",
                    "pcfIncludingBiogenicUptake": "40.5", "fossilCarbonContent": "8.5",
                    "fossilGhgEmissions": "41.2", "packagingEmissionsIncluded": False,
                    "exemptedEmissionsPercent": "1.5",
                    "ipccCharacterizationFactors": ["AR6"],
                    "crossSectoralStandards": ["ISO14067"], "primaryDataShare": "62.5",
                    "geographyCountry": "DE"}}
    return {
        "/reports/sb253": ("/reports/sb253", {"params": sb,
                           "json": {"assurance_provider": "Acme Assurance LLP"}}),
        "/reports/iso_14064_2": ("/reports/iso_14064_2", {"params": iso, "json": {
            "baseline_justification": "metered pre-retrofit use", "project_name": "P"}}),
        "/export/{framework_key}": ("/export/sb253", {"params": {**sb, "format": "csv"},
                                    "json": {"assurance_provider": "Acme Assurance LLP"}}),
        "/compliance/{framework_key}": ("/compliance/iso_14064_2", {"params": iso, "json": {
            "baseline_justification": "metered pre-retrofit use"}}),
        "/crosswalks/chain": ("/crosswalks/chain", {"json": [
            {"from_scheme": "CPA", "from_code": "A01", "to_scheme": "CPC"}]}),
        "/pact/validate": ("/pact/validate", {"json": pact}),
        "/bills/validate": ("/bills/validate", {"json": bill}),
        "/sbti_v2/scope2_conformance": ("/sbti_v2/scope2_conformance",
                                        {"params": {"target_types": "LCE_ALIGNMENT"}}),
    }


def _allowlist():
    return set(getattr(main_mod, "_READ_ONLY_POST_ROUTES", frozenset()))


def _gated(dependant) -> bool:
    """Whether a route reaches the write gate, directly or through `current_org`."""
    return any(d.call in (main_mod.current_principal, main_mod.current_org) or _gated(d)
               for d in dependant.dependencies)


def test_the_allowlist_is_pinned_and_every_entry_is_a_gated_post_route():
    """An entry naming no route, or a route the gate never sees, is a promise nothing
    keeps; the set itself is pinned so widening it is a reviewed change."""
    assert _allowlist() == EXPECTED
    for template in sorted(EXPECTED):
        routes = [r for r in main_mod.app.routes
                  if isinstance(r, APIRoute) and r.path == template and "POST" in r.methods]
        assert len(routes) == 1, f"no POST route {template}"
        assert _gated(routes[0].dependant), f"{template} never reaches the write gate"


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("template", sorted(EXPECTED))
def test_a_read_credential_gets_each_read_only_post(env, template, reader):
    """On main each of these answered 403 'this credential is read-only'."""
    client, _engine, reqs = env
    url, kw = reqs[template]
    as_org = client.post(url, headers={H: "orgkey"}, **kw)
    assert as_org.status_code == 200, f"{url}: the request itself is bad: {as_org.text[:200]}"
    r = client.post(url, headers={H: reader}, **kw)
    assert r.status_code == 200, f"{reader} POST {url} -> {r.status_code} {r.text[:160]}"


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("url,kw", [
    # a real write beside an allowlisted one: the match is by template, not by prefix
    ("/crosswalks/own", {"params": {"from_scheme": "CHART_OF_ACCOUNTS", "to_scheme": "CPC",
                                    "table_version": "v1"},
                         "json": {"source": "ledger"}}),
    # a POST that sounds like a read and writes the exception register
    ("/activities/screen", {}),
    ("/reporting_periods", {"params": {"label": "FY26", "start_date": "2026-01-01",
                                       "end_date": "2026-12-31"}}),
])
def test_a_read_credential_is_still_refused_a_real_write(env, url, kw, reader):
    """The negative control: the same credentials, POSTing to routes that write."""
    client, _engine, _reqs = env
    r = client.post(url, headers={H: reader}, **kw)
    assert r.status_code == 403, f"{reader} POST {url} -> {r.status_code} {r.text[:160]}"
    assert "read-only" in r.json()["detail"]
    assert client.post(url, headers={H: "orgkey"}, **kw).status_code == 200, \
        "the control request must be one the gate is the only thing refusing"


@pytest.mark.parametrize("template", sorted(EXPECTED))
def test_no_allowlisted_route_writes(env, template):
    """The promise the allowlist rests on, measured at the database: a read credential
    running each route executes no INSERT, UPDATE or DELETE. GET /me first, so the
    token's once-a-day `last_used_at` stamp is not mistaken for the route's write."""
    client, engine, reqs = env
    url, kw = reqs[template]
    assert client.get("/me", headers={H: "firm_read"}).status_code == 200
    writes = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            writes.append(statement.strip()[:160])

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        r = client.post(url, headers={H: "firm_read"}, **kw)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    assert r.status_code == 200, f"POST {url} -> {r.status_code}: the route never ran"
    assert writes == [], f"POST {url} wrote: {writes}"
