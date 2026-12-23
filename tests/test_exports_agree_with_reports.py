"""An exported or checklisted report says what the report's own route says.

`/export/{key}` (CSV and PDF) and `/compliance/{key}` render a framework through
`export.BUILDERS`, and each builder read the request in its own way. Where that reading
differed from the route's, the filed document contradicted the JSON report. Measured on
the tree this was fixed on:

    sb253   no level given: the JSON said level "none", not ready; the CSV said
            "limited" and filing_ready True, so the filed document claimed an assurance
            the preparer never stated.
    secr    the export dropped intensity_denominator_period_days and comparative_run_id:
            the JSON was ready with no blockers, the CSV refused the period as missing.
    cdp     the export dropped intensity_denominator_period_days, likewise.
    esrs_e1 the export dropped revenue_period_days and comparative_run_id, likewise.
    neutrality, assurance_readiness
            an organisation with no run: the route answered 404, the export a 200 CSV.
    removals the export filed another payload, without the gross, removals and net.
    every input the route refuses (a 422, or a 400 from its check) the export took, or
            refused with another status, or ("maybe" for a boolean) read as False.
    PDF     the SB 253 assurance provider and the ISO 14064-2 project and baseline
            justification were in the CSV and not in the PDF; and a text input with a
            "<" in it (a unit, a jurisdiction, a currency) made the PDF a 500 where the
            route answered 200, because the PDF read the route's text as markup.
    SPA     the SB 253 form opened on assurance level "limited", the API's default "none".

The fix is one reading of the request: the builder parses it with the route's own
declaration and renders the route's own computation. This file holds that by
DIFFERENCE rather than by listing what each report ought to say. For every framework
with both a report route and an export builder, one request goes to the route, to
/export and to /compliance, and the CSV must be the route's JSON field for field and in
order, the checklist the one the route's payload earns, and a refusal the same refusal.

The requests are an API caller's (only what the route requires; every input the route
declares) and the SPA's own (`reportRequests` in frameworks.ts, run under node by
tests/spa_report_requests.mjs, with the form's defaults).
"""
import csv
import io
import typing

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import (ActivityRecord, EmissionFactor, LcaAssessment, LcaItem,
                        Organisation)
from app.reports.compliance import evaluate
from app.reports.export import BUILDERS, _flatten
from app.services.calc import compute_co2e
from app.services.csv_cells import cell
from app.services.report_narrative import REPORT_NARRATIVE_BODIES, narrative_keys
from tests.scope3_util import make_period, screen_complete

H, HF = {"X-API-Key": "ka"}, {"X-API-Key": "kf"}

# Ids are filled in by the fixture. Every other value differs from the route's default,
# so an input the export dropped would read as a difference (the guard below checks).
_VALUES = {
    "intensity_denominator": "2.5", "intensity_denominator_unit": "GBP m revenue",
    "intensity_denominator_period_days": "365", "net_revenue_millions": "12.5",
    "revenue_period_days": "365", "revenue_currency": "GBP",
    "credits_as_of": "2025-12-31T00:00:00+00:00", "assurance_level": "reasonable",
    "jurisdiction": "UK_SRS", "jurisdiction_reference": "California SB 261",
    "verification_status": "third_party_limited", "current_year": "2025",
    "submission_year": "2025",
    "basis": "market", "scheme": "UK ETS", "verified": "true", "reporting_year": "2025",
    "year": "2027", "ets_price_eur_per_t": "80", "denominator_unit": "FTE",
    "has_environmental_policy": "true", "iso_14001_certified": "true",
    "published_sustainability_report": "true", "include_scope3": "false",
    "as_of": "2025-12-31", "portfolio_value_millions": "50",
    "portfolio_value_currency": "USD", "fx_year": "2025", "leakage_tco2e": "0.05",
    "pcr_reference": "PCR 2019:14 v1.3", "programme_operator": "EPD International",
    "gia_unit": "m2 GIA",
}
_ID_PARAMS = ("run_id", "comparative_run_id", "base_run_id", "baseline_run_id",
              "project_run_id", "current_run_id", "target_id", "assessment_id")


class World:
    pass


@pytest.fixture
def w():
    """The real app over one database: two screened, period-scoped years of activity,
    an LCA assessment, a target, and an organisation with no run at all."""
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
    org = Organisation(name="Alpha", api_key_hash=main_mod._hash_key("ka"))
    fresh = Organisation(name="Fresh", api_key_hash=main_mod._hash_key("kf"))
    db.add_all([org, fresh]); db.commit(); db.refresh(org)
    factors = {}
    for cat, value in (("electricity", 0.17), ("gas", 0.184)):
        f = EmissionFactor(source="DEFRA_DEMO", version="2024.1", geography="GB",
                           year=2024, category=cat, subcategory="", unit="kWh",
                           gwp_set="AR6", value=value)
        db.add(f); db.commit(); db.refresh(f)
        factors[cat] = f
    for year, kwh in ((2024, 120.0), (2025, 100.0)):
        for month in range(1, 13):
            for cat, f in factors.items():
                db.add(ActivityRecord(organisation_id=org.id, date=f"{year}-{month:02d}-15",
                                      category=cat, subcategory="", description="",
                                      quantity=kwh, unit="kWh", geo="GB", factor_id=f.id))
    db.commit()
    runs = {}
    for year in (2024, 2025):
        p = make_period(db, org.id, label=f"FY{year}", start=f"{year}-01-01",
                        end=f"{year}-12-31")
        screen_complete(db, org.id, p.id, compute_co2e(db, org.id, reporting_period_id=p.id))
        runs[year] = compute_co2e(db, org.id, reporting_period_id=p.id).id
    compute_co2e(db, org.id)        # the LATEST run, so a dropped run_id is not a no-op
    a = LcaAssessment(organisation_id=org.id, name="Panel", standard="en_15804",
                      functional_unit="1 m2", functional_unit_quantity=1.0, gwp_set="AR6",
                      created_at="2025-06-30T00:00:00+00:00")
    db.add(a); db.commit(); db.refresh(a)
    db.add(LcaItem(assessment_id=a.id, stage="A1-A3", description="", quantity=10.0,
                   unit="kWh", factor_id=factors["electricity"].id, allocation_factor=1.0))
    db.commit()
    e = World()
    e.c = TestClient(main_mod.app)
    e.r24, e.r25, e.assessment = runs[2024], runs[2025], a.id
    t = e.c.post("/targets", headers=H, params={
        "name": "SBT", "target_type": "near_term", "base_run_id": e.r24, "base_year": 2024,
        "target_year": 2030, "target_reduction_pct": 0.42, "scope_coverage": "1+2"})
    assert t.status_code == 200, t.text
    e.target = t.json()["id"]
    e.values = {**_VALUES, "run_id": e.r25, "comparative_run_id": e.r24,
                "base_run_id": e.r24, "baseline_run_id": e.r24, "project_run_id": e.r25,
                "current_run_id": e.r25, "target_id": e.target, "assessment_id": a.id}
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _report_route(key):
    """The GET route whose JSON the documents of `key` must agree with."""
    found = [r for r in main_mod.app.routes if isinstance(r, APIRoute) and "GET" in r.methods
             and r.path in (f"/reports/{key}", f"/reports/{key}/{{assessment_id}}")]
    assert len(found) == 1, f"{key}: {[r.path for r in found]}"
    return found[0]


def _fields(route):
    return [*route.dependant.path_params, *route.dependant.query_params]


def _declared(key):
    """{name: required} for every input the route declares: query, and the id in its path."""
    return {f.name: f.required for f in _fields(_report_route(key))}


def _rows(payload):
    """A payload as the CSV writes it: (section, field, value), in order, each cell as
    csv_cells.cell writes it (text a spreadsheet would evaluate, such as a "==" comparator,
    starts with a quote)."""
    out = []
    for path, value in _flatten(payload):
        head, _, tail = path.partition(".")
        out.append([cell(head), cell(tail or head), "" if value is None else str(cell(value))])
    return out


def _ask(w, key, query, body, hdr=H):
    """The route's answer, the CSV export's and the checklist's, to one request."""
    route = _report_route(key)
    path, rq = route.path, dict(query)
    if "{assessment_id}" in path:
        path = path.replace("{assessment_id}", str(rq.pop("assessment_id")))
    method = "GET" if body is None else "POST"
    kw = {} if body is None else {"json": body}
    return (w.c.request(method, path, params=rq, headers=hdr, **kw),
            w.c.request(method, f"/export/{key}", params={**query, "format": "csv"},
                        headers=hdr, **kw),
            w.c.request(method, f"/compliance/{key}", params=query, headers=hdr, **kw))


def _disagreement(key, route, export, check):
    """None when the export and the checklist say what the route says, else what differs."""
    if not (route.status_code == export.status_code == check.status_code):
        return (f"status: route {route.status_code} {route.text[:120]} | export "
                f"{export.status_code} {export.text[:120]} | checklist {check.status_code}")
    if route.status_code != 200:
        # The route's refusal, located where the documents take each input: an
        # assessment's id is in the route's path and in their query string.
        said = route.json()
        for f in (said.get("error") or {}).get("fields") or []:
            f["location"] = "query" if f.get("location") == "path" else f.get("location")
        if not (export.json() == said == check.json()):
            return f"refusal: route {route.text[:160]} | export {export.text[:160]}"
        return None
    report = route.json()
    rows = list(csv.reader(io.StringIO(export.text)))
    assert rows[0] == ["section", "field", "value"]
    got = [r for r in rows[1:] if r[0] != "required_data_check"]
    want = _rows({k: v for k, v in report.items() if k != "guidance"})
    if got != want:
        diff = [(i, g, x) for i, (g, x) in enumerate(zip(got, want)) if g != x][:3]
        return f"CSV != route JSON ({len(got)} rows vs {len(want)}): {diff or 'lengths'}"
    if check.json() != evaluate(key, report):
        return "the checklist is not the route payload's checklist"
    if [r for r in rows[1:] if r[0] == "required_data_check"] != _rows(
            {"required_data_check": check.json()}):
        return "the CSV's checklist is not the checklist route's"
    return None


def _narrative(key):
    return {n: f"<{key}.{n}>" for n in narrative_keys(key)} or None


def test_every_builder_has_a_report_route_to_agree_with():
    """The guard on the guard: the set this file compares is every builder, not a
    subset that happened to have a route."""
    assert len(BUILDERS) >= 27
    for key in sorted(BUILDERS):
        assert _report_route(key) is not None


def test_every_declared_input_has_a_test_value(w):
    """A route that grows an input this file has no value for fails here by name,
    rather than going untested in the export it would also have to reach."""
    missing = sorted({(k, n) for k in BUILDERS for n in _declared(k)
                      if n not in w.values})
    assert missing == []


def test_the_bare_request_documents_say_what_the_route_says(w):
    """Only what the route REQUIRES, as an API caller sends it. Every default is the
    route's, so this is where a builder's own default (SB 253's "limited") shows."""
    failures = []
    for key in sorted(BUILDERS):
        query = {n: w.values[n] for n, required in _declared(key).items()
                 if required or n == "run_id"}
        why = _disagreement(key, *_ask(w, key, query, None))
        if why:
            failures.append(f"{key} {query}: {why}")
    assert failures == [], "\n".join(failures)


def test_every_declared_input_reaches_the_documents(w):
    """Every input the route declares, each with a value that is not its default, and
    the narrative in the body. Where the route reads an input the builder dropped, the
    CSV differs here."""
    failures = []
    for key in sorted(BUILDERS):
        query = {n: w.values[n] for n in _declared(key)}
        why = _disagreement(key, *_ask(w, key, query, _narrative(key)))
        if why:
            failures.append(f"{key}: {why}")
    assert failures == [], "\n".join(failures)


def test_the_full_request_is_one_the_routes_answer_as_ready(w):
    """The comparison above is only as strong as the reports it compares. Agreeing that
    every report is refused would say nothing about an input that clears a gate, so the
    reports whose readiness turned on a dropped input must be READY here, on the route."""
    for key, flag in (("secr", "disclosure_ready"), ("cdp", "submission_ready"),
                      ("esrs_e1", "disclosure_ready"), ("gri", "disclosure_ready")):
        query = {n: w.values[n] for n in _declared(key)}
        if key == "esrs_e1":
            query["revenue_currency"] = "EUR"          # a GBP revenue needs an FX rate
        route, export, check = _ask(w, key, query, None)
        assert route.status_code == 200, route.text[:200]
        assert route.json()[flag] is True, (key, route.json().get("blockers"))
        assert _disagreement(key, route, export, check) is None, key


def test_each_input_is_seen_by_the_route_in_this_fixture(w):
    """An input the export drops is caught above only if the route's answer moves with
    it. Measured per input: dropping it from the full request must change the route's
    JSON, or it is named here with the reason this fixture cannot see it."""
    unseen = set()
    for key in sorted(BUILDERS):
        query = {n: w.values[n] for n in _declared(key)}
        body = _narrative(key)
        full = _ask(w, key, query, body)[0]
        for name in query:
            if name == "assessment_id":             # the route cannot be asked without it
                continue
            less = _ask(w, key, {k: v for k, v in query.items() if k != name}, body)[0]
            if (less.status_code, less.text) == (full.status_code, full.text):
                unseen.add((key, name))
    # Measured: every declared input moves its route's answer in this fixture, some only
    # by being echoed in the payload, which is enough. An export that dropped the input
    # would not echo it either. An input added later that moves nothing here needs a
    # fixture that can see it, not an exemption.
    assert unseen == set(), sorted(unseen)


def test_the_spa_s_own_requests_are_answered_alike(w):
    """The page's code builds and sends the requests (tests/spa_report_requests.mjs),
    from the untouched form (its defaults and the ids a preparer types) and from a form
    with every input filled in; each is replayed here as sent, and the export and
    checklist must agree with the report it generated."""
    from tests.test_spa_report_requests import _record
    typed = {"sbti": {"target_id": str(w.target)}, "csddd": {"target_id": str(w.target)},
             "iso_14064_2": {"baseline_run_id": str(w.r24), "project_run_id": str(w.r25)}}
    filled = {k: {n: str(w.values[n]) for n in _declared(k) if n in w.values} | typed.get(k, {})
              | (_narrative(k) or {}) for k in BUILDERS}
    plan = {"baseUrl": "http://testserver", "apiKey": "ka", "runId": w.r25,
            "assessmentId": str(w.assessment)}
    cases = [*_record({**plan, "cases": [{"key": k, "vals": typed.get(k, {})}
                                         for k in sorted(BUILDERS)]}),
             *_record({**plan, "cases": [{"key": k, "vals": filled[k]}
                                         for k in sorted(BUILDERS)]})]
    assert sorted(c["key"] for c in cases) == sorted([*BUILDERS, *BUILDERS])
    failures = []
    for case in cases:
        answers = {}
        for call in case["calls"]:
            req, = call["requests"]
            answers[call["action"]] = w.c.request(req["method"], req["url"],
                                                  headers=req["headers"],
                                                  content=req["body"])
        why = _disagreement(case["key"], answers["report"], answers["export.csv"],
                            answers["compliance"])
        if why:
            failures.append(f"{case['key']}: {why}")
        assert answers["export.pdf"].status_code == answers["report"].status_code
    assert failures == [], "\n".join(failures)


def test_an_organisation_with_no_run_is_told_alike_everywhere(w):
    """No run_id and no run yet: every run-scoped report answers the same way on its
    route, in its export and in its checklist."""
    failures = []
    for key in sorted(k for k in BUILDERS if "run_id" in _declared(k)):
        why = _disagreement(key, *_ask(w, key, {}, None, hdr=HF))
        if why:
            failures.append(f"{key}: {why}")
    assert failures == [], "\n".join(failures)


def _types(field):
    """The types an input admits, read through Optional and a constraint (`DbInt` is an
    `Annotated[int, ...]`: read as itself, every integer input went untried here)."""
    ann = field.field_info.annotation
    if typing.get_origin(ann) is typing.Annotated:
        ann = typing.get_args(ann)[0]
    return {typing.get_args(a)[0] if typing.get_origin(a) is typing.Annotated else a
            for a in typing.get_args(ann) or (ann,)}


def _malformed(field):
    """Values of the input's own type that its route must refuse, or else take: one it
    cannot parse, one that is not finite, one that is not positive."""
    types = _types(field)
    if bool in types:
        return ["maybe"]
    if float in types:
        return ["abc", "nan", "-1"]
    if int in types:
        return ["abc", "-1"]
    return []


def test_a_refused_input_is_refused_alike(w):
    """Each typed input in turn, on the full request. Whatever the route answers — a 422
    from its declaration, a 400 from its check, a 404 for a run that is not this
    organisation's, or a 200 that takes the value — the export and the checklist answer
    the same."""
    failures, refused = [], 0
    for key in sorted(BUILDERS):
        query = {n: w.values[n] for n in _declared(key)}
        for field in _fields(_report_route(key)):
            for bad in _malformed(field):
                answers = _ask(w, key, {**query, field.name: bad}, _narrative(key))
                refused += answers[0].status_code != 200
                why = _disagreement(key, *answers)
                if why:
                    failures.append(f"{key} {field.name}={bad}: {why}")
    # The guard: the routes were made to refuse. A constraint read as the input's type
    # left every integer input untried, and 39 of the 86 refusals; the floor sits near 86.
    assert refused >= 80, refused
    assert failures == [], "\n".join(failures)


def test_an_organisation_with_no_run_yet_is_told_so_in_a_200(w):
    """A report asked for no particular run is about the latest, and with none yet it is
    a 200 that says so; a 404 says the run named is not this organisation's
    (tests/test_tenant_id_reads_404.py). Neutrality and assurance readiness answered 404
    on the route while their exports filed the 200. (CSDDD and TCFD say it in the
    blockers of the one section a run feeds, not at the top.)"""
    failures = []
    for key in sorted(k for k in BUILDERS if "run_id" in _declared(k)):
        r = _ask(w, key, {}, None, hdr=HF)[0]
        if r.status_code != 200 or "no calculation run exists" not in r.text:
            failures.append(f"{key}: {r.status_code} {r.text[:160]}")
    assert failures == [], "\n".join(failures)


def test_the_filed_pdf_prints_the_narrative_it_was_sent(w):
    """Every narrative input of every report that takes one, sent in the POST form's
    body. The CSV printed each; the PDF, the document that is filed, printed none. The
    text carries markup characters because it is the preparer's, printed as typed."""
    failures = []
    for key in sorted(REPORT_NARRATIVE_BODIES):
        query = {n: w.values[n] for n in _declared(key)}
        sent = {n: f"<b>{key}:{n}</b> & <i>Co" for n in narrative_keys(key)}
        r = w.c.post(f"/export/{key}", params={**query, "format": "pdf"}, headers=H,
                     json=sent)
        assert r.status_code == 200, r.text[:200]
        text = _pdf_text(r)
        failures += [f"{key}.{n}" for n, v in sent.items()
                     if "".join(v.split()).lower() not in text]
    assert failures == [], f"the PDF does not print {failures}"


def _pdf_text(r):
    from pypdf import PdfReader
    return "".join("".join(p.extract_text() for p in PdfReader(io.BytesIO(r.content)).pages)
                   .split()).lower()


def test_the_filed_pdf_prints_text_as_text(w):
    """Every text input of every report, and an organisation's name, with markup
    characters in them. Where the route answers, the PDF answers; wherever the PDF
    prints the text, it prints it as the route has it, tags and all."""
    c = TestClient(main_mod.app, raise_server_exceptions=False)
    failures, printed = [], 0
    for key in sorted(BUILDERS):
        query = {n: w.values[n] for n in _declared(key)}
        for field in _fields(_report_route(key)):
            if str not in _types(field):
                continue
            q, body = {**query, field.name: "<i>Zq9 & co"}, _narrative(key)
            route = _ask(w, key, q, body)[0]
            pdf = c.request("GET" if body is None else "POST", f"/export/{key}",
                            params={**q, "format": "pdf"}, headers=H,
                            **({} if body is None else {"json": body}))
            if pdf.status_code != route.status_code:
                failures.append(f"{key}.{field.name}: route {route.status_code}, PDF "
                                f"{pdf.status_code} {pdf.text[:100]}")
            elif pdf.status_code == 200:
                text = _pdf_text(pdf)
                printed += text.count("<i>zq9&co")
                if text.count("zq9") != text.count("<i>zq9&co"):
                    failures.append(f"{key}.{field.name}: the PDF printed it without its tags")
    reg = c.post("/organisations", params={"name": "<i>Zq8 & co"})
    assert reg.status_code == 200, reg.text
    pdf = c.get("/export/neutrality", params={"format": "pdf"},
                headers={"X-API-Key": reg.json()["api_key"]})
    if pdf.status_code != 200 or "<i>zq8&co" not in _pdf_text(pdf):
        failures.append(f"organisation name: PDF {pdf.status_code} {pdf.text[:100]}")
    assert failures == [], "\n".join(failures)
    assert printed >= 5, printed          # the guard: text inputs do reach the PDF


def test_the_spa_opens_every_input_on_the_api_s_own_default():
    """A form a preparer never touches sends what the API assumes when it is not told,
    and nothing else: an input the API assumes nothing for opens empty. SB 253's
    assurance level opened on "limited", so every filing generated from the untouched
    form asserted an assurance engagement nobody had stated. Text fields did the same
    with figures: an intensity denominator of 1.0 "unit" over 365 days filed CDP, GRI
    and EcoVadis documents stamped DISCLOSURE-READY on a ratio nobody supplied, a
    leakage of 0 told ISO 14064-2 an assessment had found none, a CBAM price of 80 and
    a revenue of 10 million cleared gates that ask for the preparer's own figure, and a
    "false" high-income country answered SBTi v2's question for the preparer. An input
    the API requires is the question the form asks, so it opens unanswered: CBAM's year
    opened on 2026 and the EU Taxonomy's on 2025, a declaration's year nobody chose."""
    from fastapi.dependencies.utils import request_params_to_args
    from tests.test_spa_report_requests import _record
    plan = {"baseUrl": "http://testserver", "apiKey": "k", "runId": 1, "assessmentId": "1"}
    keys = [c["key"] for c in _record({**plan, "cases": "*"})]
    routes = {r.path: r for r in main_mod.app.routes
              if isinstance(r, APIRoute) and "GET" in r.methods}
    compared, required, failures = 0, set(), []
    for case in _record({**plan, "cases": [{"key": k, "vals": {}} for k in keys]}):
        route = routes.get(case["path"]) or routes.get(case["path"] + "/{assessment_id}")
        declared = {f.name: f for f in _fields(route)} if route else {}
        for name in case["params"]:
            field, opens = declared.get(name), case["vals"][name]
            # A narrative input is no GET's (its body model defaults it to nothing).
            if field is None:
                continue
            if field.required:              # a year, a target: the API assumes nothing
                required.add(f"{case['key']}.{name}")
                if opens != "":
                    failures.append(f"{case['key']}.{name}: the API requires it, and the "
                                    f"form answers it with {opens!r}")
                continue
            compared += 1
            if name in case["choices"] and opens not in case["choices"][name]:
                failures.append(f"{case['key']}.{name}: opens on {opens!r}, not a choice")
            if opens == "":                 # the page sends nothing: the API's default
                continue
            values, errors = request_params_to_args([field], {name: opens})
            if errors or values[name] != field.default:
                failures.append(f"{case['key']}.{name}: the form opens on {opens!r}, "
                                f"the API assumes {field.default!r}")
    assert compared >= 45, compared
    assert {"cbam.year", "eu_taxonomy.reporting_year", "sbti.target_id"} <= required, required
    assert failures == [], "\n".join(failures)
