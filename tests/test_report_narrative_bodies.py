"""A report's narrative never travels in a URL, on any path that renders the report.

`/reports/sb253` and `/reports/iso_14064_2` refuse the assurance provider, the baseline
justification and the project name in the query string, because the production access
log keeps a URL verbatim, refused requests included. But `/export/{key}` and
`/compliance/{key}` render the same reports through the same builders and never asked:
they read those keys from the URL and printed the provider into the CSV and PDF a
preparer files. The SPA sent all three in the URL as well, so Generate failed with a 400
after the text had reached the log, and the export then carried it out through the URL.

The rule now has one source, a per-framework map of narrative keys, read by every route
that renders a report. The GET forms refuse those keys, naming the POST that takes them,
and refuse a body they would ignore; POST forms of /export and /compliance take them in
a JSON body, which the OpenAPI document states per report. The SPA marks the same keys
narrative in frameworks.ts and sends them in that body, which the last test holds to the
API's own answers (tests/test_spa_report_requests.py runs the code that sends them).
"""
import csv
import io
import json
import pathlib
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import ActivityRecord, EmissionFactor, Organisation
from app.services.calc import compute_co2e

HDR = {"X-API-Key": "ka"}
PROVIDER = "Jane Roe, Acme Assurance LLP"
JUSTIFICATION = ("Per J. Roe's memo: the pre-retrofit boiler's metered use over the same "
                 "twelve months, adjusted for degree days.")
PROJECT = "Roe farm boiler retrofit"


@pytest.fixture
def env():
    """The real app over ONE in-memory database, with a baseline and a project run."""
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
    db.add(org); db.commit(); db.refresh(org)
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh", gwp_set="AR6",
                       value=0.2)
    db.add(f); db.commit(); db.refresh(f)
    a = ActivityRecord(organisation_id=org.id, date="2025-03-01", category="electricity",
                       subcategory="", description="", quantity=1000.0, unit="kWh",
                       geo="GB", factor_id=f.id, mapping_status="approved")
    db.add(a); db.commit()
    base = compute_co2e(db, org.id)
    a.quantity = 400.0                       # the retrofit
    db.commit()
    proj = compute_co2e(db, org.id)
    ids = {"sb253": {"run_id": proj.id, "assurance_level": "limited"},
           "iso_14064_2": {"baseline_run_id": base.id, "project_run_id": proj.id,
                           "leakage_tco2e": 0},
           "secr": {"run_id": proj.id}}
    try:
        yield TestClient(main_mod.app), ids
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _csv_rows(text):
    return list(csv.reader(io.StringIO(text)))


# Every route that renders one of these reports, and every query it takes besides.
_ROUTES = [
    ("GET", "/reports/{key}", {}), ("POST", "/reports/{key}", {}),
    ("GET", "/compliance/{key}", {}), ("POST", "/compliance/{key}", {}),
    ("GET", "/export/{key}", {"format": "csv"}), ("GET", "/export/{key}", {"format": "pdf"}),
    ("POST", "/export/{key}", {"format": "csv"}), ("POST", "/export/{key}", {"format": "pdf"}),
]
_NARRATIVE = [("sb253", "assurance_provider"), ("iso_14064_2", "baseline_justification"),
              ("iso_14064_2", "project_name")]


@pytest.mark.parametrize("key,param", _NARRATIVE)
@pytest.mark.parametrize("method,path,extra", _ROUTES)
def test_every_report_route_refuses_the_narrative_in_the_url(env, key, param, method,
                                                              path, extra):
    """One rule on every path. On main the four /reports forms refused it while GET
    /export printed the provider into a 200 CSV and GET /compliance answered 200."""
    client, ids = env
    r = client.request(method, path.format(key=key), headers=HDR,
                       params={**ids[key], **extra, param: PROVIDER})
    assert r.status_code == 400, f"{method} {path} -> {r.status_code}"
    assert r.json()["error"]["context"]["moved_parameters"] == [param]
    assert "Jane Roe" not in r.text, "the refusal echoed the narrative it refused"


def test_the_export_body_form_prints_the_provider_and_changes_nothing_else(env):
    """The POST form is the GET's document with the narrative read from the body: the
    one row that differs is the provider's, which the GET cannot carry."""
    client, ids = env
    q = {**ids["sb253"], "format": "csv"}
    posted = client.post("/export/sb253", headers=HDR, params=q,
                         json={"assurance_provider": PROVIDER})
    got = client.get("/export/sb253", headers=HDR, params=q)
    assert posted.status_code == 200 and got.status_code == 200, posted.text[:200]
    assert posted.headers["content-type"].startswith("text/csv")
    p_rows, g_rows = _csv_rows(posted.text), _csv_rows(got.text)
    assert len(p_rows) == len(g_rows) > 10
    changed = [(g, p) for g, p in zip(g_rows, p_rows) if g != p]
    assert changed == [(["assurance", "provider", ""], ["assurance", "provider", PROVIDER])]

    pdf = client.post("/export/sb253", headers=HDR, params={**ids["sb253"], "format": "pdf"},
                      json={"assurance_provider": PROVIDER})
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_the_iso_14064_2_body_reaches_the_checklist_and_the_document(env):
    """Measured on the checklist, which reads the payload the builder produced: the
    baseline justification is MISSING without the body and PRESENT with it."""
    client, ids = env
    q = ids["iso_14064_2"]
    body = {"baseline_justification": JUSTIFICATION, "project_name": PROJECT}

    def justification_status(check):
        row, = [r for r in check["requirements"]
                if r["requirement"] == "Justification of the baseline as a counterfactual"]
        return row["status"]

    without = client.get("/compliance/iso_14064_2", headers=HDR, params=q)
    posted = client.post("/compliance/iso_14064_2", headers=HDR, params=q, json=body)
    assert without.status_code == 200 and posted.status_code == 200, posted.text[:200]
    assert justification_status(without.json()) == "missing"
    assert justification_status(posted.json()) == "present"

    exported = client.post("/export/iso_14064_2", headers=HDR,
                           params={**q, "format": "csv"}, json=body)
    assert exported.status_code == 200, exported.text[:200]
    rows = _csv_rows(exported.text)
    assert ["project", "name", PROJECT] in rows
    assert ["project", "baseline_justification", JUSTIFICATION] in rows


@pytest.mark.parametrize("path", ["/export/sb253", "/compliance/sb253",
                                  "/export/secr", "/compliance/secr"])
def test_a_body_key_this_report_does_not_take_is_refused_not_dropped(env, path):
    """A key the report does not take, or one belonging to another report, would
    otherwise be accepted and filed as nothing under a 200."""
    client, ids = env
    q = {**ids["sb253"], "format": "csv"}
    r = client.post(path, headers=HDR, params=q, json={"project_name": PROJECT})
    assert r.status_code == 422, f"{path} -> {r.status_code}"
    assert "project_name" in r.json()["detail"]
    # The same route with no body, or an empty one, is the GET's report.
    for kw in ({}, {"json": {}}):
        ok = client.post(path, headers=HDR, params=q, **kw)
        assert ok.status_code == 200, f"{path} {kw} -> {ok.status_code} {ok.text[:160]}"


# --- a GET form names the POST that takes its narrative, and never ignores a body -------

# The GET form of a route with a POST form for the same report, and the narrative that
# POST takes (None: the report takes none).
_GET_FORMS = [
    ("/reports/sb253", "sb253", {}, {"assurance_provider": PROVIDER}),
    ("/compliance/sb253", "sb253", {}, {"assurance_provider": PROVIDER}),
    ("/export/sb253", "sb253", {"format": "csv"}, {"assurance_provider": PROVIDER}),
    ("/reports/iso_14064_2", "iso_14064_2", {}, {"project_name": PROJECT}),
    ("/compliance/iso_14064_2", "iso_14064_2", {}, {"project_name": PROJECT}),
    ("/export/iso_14064_2", "iso_14064_2", {"format": "csv"}, {"project_name": PROJECT}),
    ("/compliance/secr", "secr", {}, None),
    ("/export/secr", "secr", {"format": "csv"}, None),
]


@pytest.mark.parametrize("path,key,extra,body", [f for f in _GET_FORMS if f[3]])
def test_a_get_refusing_the_narrative_names_the_post_that_takes_it(env, path, key, extra,
                                                                  body):
    """The refusal's advice was "Resend them as JSON in the request body", which a client
    can follow on the same GET, where a body is never read. It names the POST now, and
    following it to the letter files the report with the narrative in it."""
    client, ids = env
    q = {**ids[key], **extra}
    r = client.get(path, headers=HDR, params={**q, **body})
    assert r.status_code == 400, r.text[:200]
    remedy = r.json()["error"]["context"]["remedy"]
    assert remedy.startswith(f"POST {path} "), remedy
    assert f"POST {path}" in r.json()["detail"]
    followed = client.post(path, headers=HDR, params=q, json=body)
    assert followed.status_code == 200, followed.text[:200]
    if not path.startswith("/compliance"):          # the checklist does not echo it
        assert next(iter(body.values())) in followed.text


@pytest.mark.parametrize("framing", ["content-length", "chunked"])
@pytest.mark.parametrize("path,key,extra,body", _GET_FORMS)
def test_a_get_with_a_body_is_refused_not_ignored(env, path, key, extra, body, framing):
    """A GET never reads a body. Sent the provider in one, GET /export/sb253 answered 200
    with a CSV whose provider row was empty: the narrative dropped from the filing under
    a success. Refused now, on every GET form; the controls vary only the body."""
    client, ids = env
    q = {**ids[key], **extra}
    raw = json.dumps(body or {"assurance_provider": PROVIDER}).encode()

    def content():
        return raw if framing == "content-length" else iter([raw])

    r = client.request("GET", path, headers={**HDR, "Content-Type": "application/json"},
                       params=q, content=content())
    assert r.status_code == 400, f"GET {path} with a body -> {r.status_code}"
    assert "Jane Roe" not in r.text and PROJECT not in r.text, "the refusal echoed it"
    remedy = r.json()["error"]["context"]["remedy"]
    assert (remedy.startswith(f"POST {path} ") if body else "no request body" in remedy), \
        remedy
    assert client.get(path, headers=HDR, params=q).status_code == 200
    empty = client.request("GET", path, headers={**HDR, "Content-Length": "0"}, params=q,
                           content=b"")
    assert empty.status_code == 200, "an empty body is no body"
    # A credential failure is still a 401 first, whatever the body.
    assert client.request("GET", path, params=q, content=content()).status_code == 401


def test_the_openapi_document_states_the_body_each_report_takes(env):
    """The POST forms validate the body against the report's own model, chosen by the
    path, and the document called that body "any object": a client generated from it
    could not learn which keys a report takes, though every other key is a 422. Held
    here to what the routes DO, not to the map the document is drawn from: the keys
    documented for a report are the keys its GET refuses in the URL and its POST prints,
    and every report documented with none refuses no URL key and takes no body key."""
    from app.reports.export import BUILDERS
    client, ids = env
    spec = client.get("/openapi.json").json()
    documented = None
    for route in ("/export/{framework_key}", "/compliance/{framework_key}"):
        post = spec["paths"].get(route, {}).get("post") or {}
        schema = (post.get("requestBody") or {}).get("content", {}) \
            .get("application/json", {}).get("schema")
        assert schema, f"POST {route} documents no JSON body"
        assert "$ref" not in json.dumps(schema), "a reference the document may not carry"
        objects = [v for v in schema.get("anyOf", []) if v.get("type") == "object"]
        assert {"type": "null"} in schema["anyOf"], "no body at all is accepted"
        assert objects and all(v.get("additionalProperties") is False for v in objects)
        named = {v["x-framework-key"]: set(v["properties"]) for v in objects
                 if "x-framework-key" in v}
        rest = [v for v in objects if "x-framework-key" not in v]
        assert len(rest) == 1 and rest[0]["properties"] == {}, rest
        assert documented in (None, named), "the two routes document different bodies"
        documented = named
    assert documented and all(documented.values()), documented
    assert set(documented) <= set(BUILDERS), "a body documented for no report"
    # Probed with every key the routes could refuse, not only the documented ones: a
    # report left out of the document would otherwise never be asked about its own.
    from app.services.report_narrative import REPORT_NARRATIVE_BODIES
    every_key = set().union(*documented.values(),
                            *(m.model_fields for m in REPORT_NARRATIVE_BODIES.values()))
    for key in sorted(BUILDERS):
        r = client.get(f"/compliance/{key}", headers=HDR,
                       params={**ids.get(key, {}), **{k: "x" for k in every_key}})
        moved = (r.json().get("error") or {}).get("context") or {}
        assert set(moved.get("moved_parameters", [])) == documented.get(key, set()), key
    for key, props in documented.items():
        values = {p: f"<{key}.{p}>" for p in sorted(props)}
        r = client.post(f"/export/{key}", headers=HDR,
                        params={**ids[key], "format": "csv"}, json=values)
        assert r.status_code == 200, r.text[:200]
        assert all(v in r.text for v in values.values()), f"{key}: not all printed"
        stray = client.post(f"/export/{key}", headers=HDR,
                            params={**ids[key], "format": "csv"}, json={"stray": "x"})
        assert stray.status_code == 422
    for body, status in (({}, 200), ({"assurance_provider": "x"}, 422)):
        r = client.post("/compliance/secr", headers=HDR, params=ids["secr"], json=body)
        assert r.status_code == status, (body, r.text[:200])


# --- the SPA sends in the body exactly what the API refuses in the URL ----------------

FRAMEWORKS_TS = pathlib.Path("frontend/src/frameworks.ts")


def _spa_frameworks():
    """(key, path, assessment-scoped, exportable, checklist, {param: (narrative, default)})
    for every entry in the SPA's registry, read from its source."""
    src = FRAMEWORKS_TS.read_text()
    src = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    src = re.sub(r"^\s*//.*$", " ", src, flags=re.M)
    body = src.split("export const FRAMEWORKS: Framework[] = [", 1)[1]
    body = body.split("export const byCategory", 1)[0]
    starts = [m.start() for m in re.finditer(r'\{\s*key:\s*"', body)]
    out = []
    for i, s in enumerate(starts):
        chunk = body[s:starts[i + 1] if i + 1 < len(starts) else len(body)]
        params = {}
        for m in re.finditer(r'\{\s*name:\s*"([^"]+)"[^{}]*\}', chunk):
            default = re.search(r'\bdef:\s*"([^"]*)"', m.group(0))
            params[m.group(1)] = (bool(re.search(r"\bnarrative:\s*true\b", m.group(0))),
                                  default.group(1) if default else "")
        out.append((re.match(r'\{\s*key:\s*"([^"]+)"', chunk).group(1),
                    re.search(r'\bpath:\s*"([^"]+)"', chunk).group(1),
                    bool(re.search(r"\bassessmentScoped:\s*true", chunk)),
                    not re.search(r"\bexportable:\s*false", chunk),
                    not re.search(r"\bhasChecklist:\s*false", chunk),
                    params))
    return out


def test_the_spa_marks_narrative_exactly_what_the_api_refuses_in_the_url(env):
    """Measured, not named: every input of every registry form is put in the URL of the
    report's own GET (its default, or "1"), and the API's refusal decides which of them
    are narrative. One the API refuses that the SPA still puts in the URL is the 400 the
    reviewer reproduced on Generate. Where the SPA does mark one, every POST form it then
    calls must exist."""
    client, ids = env
    frameworks = _spa_frameworks()
    assert len(frameworks) > 30 and any(p for *_, p in frameworks), "parser found nothing"
    seen_narrative = []
    for key, path, scoped, exportable, checklist, params in frameworks:
        url = f"{path}/1" if scoped else path
        r = client.get(url, headers=HDR,
                       params={n: d or "1" for n, (_, d) in params.items()})
        assert r.status_code != 422, f"{url}: cannot tell ({r.text[:120]})"
        moved = set(((r.json().get("error") or {}).get("context") or {})
                    .get("moved_parameters", [])) if r.status_code == 400 else set()
        marked = {n for n, (narrative, _) in params.items() if narrative}
        assert marked == moved, (
            f"{key}: the API refuses {sorted(moved)} in the URL and frameworks.ts marks "
            f"{sorted(marked)} narrative")
        seen_narrative += [(key, n) for n in moved]
        if marked:
            q = ids.get(key, {})
            posts = [url] + ([f"/export/{key}"] if exportable else []) \
                + ([f"/compliance/{key}"] if checklist else [])
            for p in posts:
                r = client.post(p, headers=HDR, params=q, json={})
                assert r.status_code == 200, f"POST {p} -> {r.status_code} {r.text[:120]}"
    assert sorted(seen_narrative) == sorted(_NARRATIVE)
