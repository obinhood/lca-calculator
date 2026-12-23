"""Another tenant's id answers 404 on a read, exactly like an id that exists nowhere.

`GET /results/summary?run_id=<another tenant's run>` answered 200 `{run: null}`, while
`/runs/{id}/lineage` answered 404 'run not found for this organisation'. The shared run
resolver (`reports.summary._resolve_run`) scoped the lookup by tenant — so nothing leaked
— but then reported the miss as "no run yet", and every report built on it said so: SECR,
CDP, ESRS E1, GRI, SB 253, ISSB S2, TCFD, CSDDD, Scope 3, removals, ETS, ESOS, EcoVadis,
their CSV/PDF exports and their required-data checklists answered a foreign run id with
a 200 claiming "no calculation run exists" for an organisation that had runs, and the
plain-text summary printed "Total (location-based): 0.00 kgCO2e". The SPA showed that as
"No emissions inventory yet" (review of PR #153).

An EXPLICIT id that is not this tenant's is now 404 wherever it is resolved. Leaving the
id out is a different question — "the latest run" — and an organisation with no run yet
still gets its 200 "no run" answer; `test_no_run_id_still_means_the_latest_run` holds
that line.

The run-id routes are ENUMERATED from the app, not listed by hand, so a new report that
takes `run_id` is covered the day it is added. `/assurance/*` is left to its own stream.
"""
import io

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import EmissionFactor

H = "X-API-Key"
RUN_NOT_FOUND = "run not found for this organisation"
ACTIVITY_NOT_FOUND = "activity not found for this organisation"

CSV = (b"date,category,subcategory,description,quantity,unit,geo\n"
       b"2025-01-15,electricity,,Head office,1000,kWh,GB\n"
       b"2025-02-15,electricity,,Head office,900,kWh,GB\n")


class Tenant:
    pass


def _tenant(c, name):
    t = Tenant()
    t.hdr = {H: c.post("/organisations", params={"name": name}).json()["api_key"]}
    r = c.post("/activities/upload_csv", headers=t.hdr,
               files={"file": ("acts.csv", io.BytesIO(CSV), "text/csv")})
    assert r.status_code == 200, r.text
    t.periods = []
    for year in (2023, 2024, 2025):
        r = c.post("/reporting_periods", headers=t.hdr,
                   params={"label": f"FY{year}", "start_date": f"{year}-01-01",
                           "end_date": f"{year}-12-31"})
        assert r.status_code == 200, r.text
        t.periods.append(r.json()["id"])
    r = c.post("/calculate/run", headers=t.hdr,
               params={"reporting_period_id": t.periods[-1]})
    assert r.status_code == 200, r.text
    t.run = r.json()["run"]["id"]
    t.activities = [a["id"] for a in
                    c.get("/activities", headers=t.hdr).json()["items"]]
    assert t.activities
    return t


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    s = Session()
    s.add(EmissionFactor(source="TEST", version="1", geography="GB", year=2025,
                         category="electricity", subcategory="", unit="kWh",
                         gwp_set="AR6", value=0.17))
    s.commit()
    s.close()
    e = Tenant()
    e.c = TestClient(main_mod.app, raise_server_exceptions=False)
    e.a, e.b = _tenant(e.c, "Tenant A"), _tenant(e.c, "Tenant B")
    # Ids that exist nowhere: past every id either tenant was given.
    e.missing_run = max(e.a.run, e.b.run) + 1000
    e.missing_activity = max(e.a.activities + e.b.activities) + 1000
    e.missing_period = max(e.a.periods + e.b.periods) + 1000
    yield e
    main_mod.app.dependency_overrides.clear()


def _run_id_reads():
    """(method, path, where) for every READ that takes a `run_id`, from the app itself."""
    out = []
    for r in main_mod.app.routes:
        if not isinstance(r, APIRoute) or r.path.startswith("/assurance/"):
            continue
        in_path = any(p.name == "run_id" for p in r.dependant.path_params)
        in_query = any(p.name == "run_id" for p in r.dependant.query_params)
        if not (in_path or in_query):
            continue
        for method in sorted(r.methods):
            # POST /reports/* reads (it is the narrative-in-the-body form of a GET);
            # every other POST taking a run_id is a write, outside this rule's subject.
            if method == "GET" or (method == "POST" and r.path.startswith("/reports/")):
                out.append((method, r.path, "path" if in_path else "query"))
    return out


def _read(e, method, path, where, run_id, hdr):
    if where == "path":
        return e.c.request(method, path.replace("{run_id}", str(run_id)), headers=hdr)
    return e.c.request(method, path, params={"run_id": run_id}, headers=hdr)


def test_the_enumeration_finds_the_run_id_reads():
    """The guard on the guard: an enumeration that found nothing would pass every test
    below without asking a single route."""
    found = {(m, p) for m, p, _ in _run_id_reads()}
    for must in (("GET", "/results/summary"), ("GET", "/reports/summary.txt"),
                 ("GET", "/runs/{run_id}/lineage"), ("GET", "/reports/secr"),
                 ("POST", "/reports/sb253"), ("GET", "/reports/removals")):
        assert must in found, must
    assert len(found) >= 20, sorted(found)


def test_another_tenants_run_id_is_404_on_every_read(env):
    failures = []
    for method, path, where in _run_id_reads():
        r = _read(env, method, path, where, env.a.run, env.b.hdr)
        detail = r.json().get("detail") if "json" in r.headers.get("content-type", "") \
            else None
        if r.status_code != 404 or detail != RUN_NOT_FOUND:
            failures.append(f"{method} {path}: {r.status_code} {r.text[:150]}")
    assert failures == [], "\n".join(failures)


def test_a_missing_run_id_answers_exactly_what_another_tenants_does(env):
    """Same status AND same body, so the answer says nothing about whether the id
    exists for someone else."""
    failures = []
    for method, path, where in _run_id_reads():
        foreign = _read(env, method, path, where, env.a.run, env.b.hdr)
        missing = _read(env, method, path, where, env.missing_run, env.a.hdr)
        if missing.status_code != 404 or missing.text != foreign.text:
            failures.append(f"{method} {path}: missing {missing.status_code} "
                            f"{missing.text[:100]} | foreign {foreign.status_code} "
                            f"{foreign.text[:100]}")
    assert failures == [], "\n".join(failures)


def test_the_owner_reads_its_own_run_on_every_one_of_them(env):
    """The positive control: the same request with the OWNER's key is answered, so each
    404 above is about tenancy, not a route that cannot be asked."""
    failures = []
    for method, path, where in _run_id_reads():
        r = _read(env, method, path, where, env.a.run, env.a.hdr)
        if r.status_code != 200:
            failures.append(f"{method} {path}: {r.status_code} {r.text[:150]}")
    assert failures == [], "\n".join(failures)


def test_the_summary_names_the_run_it_was_asked_for(env):
    r = env.c.get("/results/summary", params={"run_id": env.a.run}, headers=env.a.hdr)
    assert r.status_code == 200 and r.json()["run"]["id"] == env.a.run
    r = env.c.get("/results/summary", params={"run_id": env.a.run}, headers=env.b.hdr)
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == RUN_NOT_FOUND
    # ... and the plain-text twin no longer prints a zero total for someone else's run.
    r = env.c.get("/reports/summary.txt", params={"run_id": env.a.run}, headers=env.b.hdr)
    assert r.status_code == 404, r.text
    assert "0.00 kgCO2e" not in r.text


def test_no_run_id_still_means_the_latest_run(env):
    """The negative control varies the cause: no id at all is "the latest run", and an
    organisation with none yet is a 200 that says so, not a 404."""
    c = env.c
    fresh = {H: c.post("/organisations", params={"name": "No runs yet"}).json()["api_key"]}
    r = c.get("/results/summary", headers=fresh)
    assert r.status_code == 200, r.text
    assert r.json()["run"] is None
    r = c.get("/reports/secr", headers=fresh)
    assert r.status_code == 200, r.text
    assert any("no calculation run exists" in b for b in r.json()["blockers"])
    r = c.get("/results/summary", headers=env.a.hdr)
    assert r.status_code == 200 and r.json()["run"]["id"] == env.a.run


# Every export builder that reads the primary `run_id`. Checked below against the inputs
# its report route declares, which are what the builder is given (an export reads its
# query string with the route's own declaration), so a report that starts taking one
# cannot be missed here.
RUN_SCOPED_BUILDERS = (
    "secr", "sb253", "esrs_e1", "issb_s2", "gri", "cdp", "tcfd", "csddd",
    "scope3_inventory", "removals", "neutrality", "assurance_readiness", "esos",
    "ets_mrv", "ecovadis",
)


def test_exports_and_checklists_refuse_another_tenants_run_like_the_report(env):
    """`/export/{key}` and `/compliance/{key}` regenerate the report from the run they are
    given; they must refuse a foreign one exactly as the report endpoint does, not file a
    CSV or a checklist saying no run exists."""
    from app.reports.export import BUILDERS
    from app.services.report_inputs import declared_inputs
    reads_run = {k for k in BUILDERS if any(f.name == "run_id" for f in declared_inputs(k))}
    assert reads_run == set(RUN_SCOPED_BUILDERS)
    failures = []
    for key in RUN_SCOPED_BUILDERS:
        for route in (f"/export/{key}", f"/compliance/{key}"):
            foreign = env.c.get(route, params={"run_id": env.a.run}, headers=env.b.hdr)
            missing = env.c.get(route, params={"run_id": env.missing_run},
                                headers=env.a.hdr)
            own = env.c.get(route, params={"run_id": env.a.run}, headers=env.a.hdr)
            if (foreign.status_code != 404 or foreign.json().get("detail") != RUN_NOT_FOUND
                    or missing.status_code != 404 or missing.text != foreign.text
                    or own.status_code != 200):
                failures.append(f"{route}: foreign {foreign.status_code} "
                                f"{foreign.text[:80]} | missing {missing.status_code} | "
                                f"own {own.status_code}")
    assert failures == [], "\n".join(failures)


def test_the_mapping_journal_of_another_tenants_activity_is_404(env):
    """It answered 200 with an empty `events` list, beside `/mappings/audit/as_at`
    which already said 404 for the same id."""
    c, aid = env.c, env.a.activities[0]
    foreign = c.get("/mappings/audit", params={"activity_id": aid}, headers=env.b.hdr)
    assert foreign.status_code == 404, foreign.text
    assert foreign.json()["detail"] == ACTIVITY_NOT_FOUND
    missing = c.get("/mappings/audit", params={"activity_id": env.missing_activity},
                    headers=env.a.hdr)
    assert missing.status_code == 404 and missing.text == foreign.text
    own = c.get("/mappings/audit", params={"activity_id": aid}, headers=env.a.hdr)
    assert own.status_code == 200, own.text
    assert own.json()["events"] and {ev["activity_id"] for ev in own.json()["events"]} == {aid}
    # The sibling, for the record: the two journal reads now agree.
    as_at = c.get("/mappings/audit/as_at", headers=env.b.hdr,
                  params={"activity_id": aid, "at": "2030-01-01T00:00:00+00:00"})
    assert as_at.status_code == 404 and as_at.json()["detail"] == ACTIVITY_NOT_FOUND
    # No activity_id is the whole journal, as before.
    whole = c.get("/mappings/audit", headers=env.b.hdr)
    assert whole.status_code == 200 and whole.json()["events"]


def test_a_screening_history_over_another_tenants_period_is_404(env):
    """Each pair was screened and a `period_not_found` comparison filed inside a 200,
    while `/reports/series_screen` already answered that same status with a 404."""
    c, b = env.c, env.b
    path = "/reports/series_screen_history"

    def ask(ids, hdr):
        return c.get(path, params={"period_ids": ",".join(map(str, ids))}, headers=hdr)

    foreign_id = env.a.periods[-1]
    foreign = ask(b.periods[:2] + [foreign_id], b.hdr)
    assert foreign.status_code == 404, foreign.text
    # The single-pair sibling's own words, so the two screens refuse alike.
    pair = c.get("/reports/series_screen", headers=b.hdr,
                 params={"current_period_id": foreign_id,
                         "baseline_period_id": b.periods[0]})
    assert pair.status_code == 404
    assert foreign.json()["detail"] == pair.json()["detail"]
    missing = ask(b.periods[:2] + [env.missing_period], b.hdr)
    assert missing.status_code == 404 and missing.text == foreign.text
    own = ask(b.periods, b.hdr)
    assert own.status_code == 200, own.text
    assert len(own.json()["comparisons"]) == 2
