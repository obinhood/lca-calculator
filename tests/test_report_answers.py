"""What a report answers when it cannot answer the question it was asked, on its route,
in its export and in its checklist.

`tests/test_exports_agree_with_reports.py` holds the three to one answer. This file
holds what that answer must be. Measured on the tree this was fixed on:

    location  /export/lca and /compliance/lca without an assessment answered 422 with
              the input located in the "path". Those URLs have no path slot for it: the
              remedy the refusal printed was one the URL could not take.
    no run    assurance readiness and neutrality, asked with no run yet, answered a
              200 with none of the verdict keys they answer over a run.
"""
from tests.test_exports_agree_with_reports import H, _declared, w  # noqa: F401
from app.reports.export import BUILDERS


def _fields(r):
    return [(f.get("location"), f.get("name"))
            for f in (r.json().get("error") or {}).get("fields") or []]


def test_a_missing_input_is_asked_for_where_the_url_takes_it(w):  # noqa: F811
    """Each input a report requires, left out of its export and its checklist in turn:
    the 422 names it where that URL takes it, and the request that does as it says is
    answered."""
    failures, asked = [], 0
    for key in sorted(BUILDERS):
        required = [n for n, req in _declared(key).items() if req]
        for name in required:
            others = {n: w.values[n] for n in required if n != name}
            for doc, extra in ((f"/export/{key}", {"format": "csv"}),
                               (f"/compliance/{key}", {})):
                asked += 1
                r = w.c.get(doc, params={**others, **extra}, headers=H)
                if r.status_code != 422 or _fields(r) != [("query", name)]:
                    failures.append(f"{doc} without {name}: {r.status_code} {r.text[:200]}")
                    continue
                remedied = w.c.get(doc, params={**others, **extra, name: w.values[name]},
                                   headers=H)
                if remedied.status_code != 200:
                    failures.append(f"{doc} with {name} where the 422 said: "
                                    f"{remedied.status_code} {remedied.text[:200]}")
    assert asked >= 14, asked          # the guard: years, a target and four assessments
    assert failures == [], "\n".join(failures)


def test_a_report_with_no_run_yet_still_gives_its_verdict(w):  # noqa: F811
    """With no run yet a report says so in a 200, and gives as a no every verdict it
    reaches over a run: each is a key a reader, a script or the PDF's banner looks for.
    Assurance readiness answered {framework, disclosure_ready, blockers} where it says
    `ready` over a run, and neutrality left out `neutral`, `claim_supportable` and its
    conformance claim: `payload["ready"]` was a KeyError, and `.get("neutral")` said
    nothing at all where the answer is no."""
    from tests.test_exports_agree_with_reports import HF, _ask
    failures, compared = [], 0
    for key in sorted(k for k in BUILDERS if "run_id" in _declared(k)):
        over_run = _ask(w, key, {n: w.values[n] for n in _declared(key)}, None, hdr=H)[0]
        no_run = _ask(w, key, {}, None, hdr=HF)[0]
        assert over_run.status_code == no_run.status_code == 200, (key, no_run.text[:200])
        ran, bare = over_run.json(), no_run.json()
        verdicts = {k for k, v in ran.items() if isinstance(v, bool)} - set(_declared(key))
        compared += len(verdicts)
        for k in sorted(verdicts | ({"framework"} & set(ran))):
            if k not in bare:
                failures.append(f"{key}: no {k!r} with no run (over a run: {ran[k]!r})")
            elif bare[k] is True:
                failures.append(f"{key}: {k} is True with no run")
    assert compared >= 15, compared
    assert failures == [], "\n".join(failures)


def test_another_organisation_s_object_answers_404_like_a_missing_one(w):  # noqa: F811
    """A report about one object, asked for another organisation's or one that does not
    exist, answers 404, the same answer on its route, its export and its checklist,
    as LCA's did and every run id does (tests/test_tenant_id_reads_404.py). EPD, RICS
    and PEF answered a 200 whose body said "assessment not found", and SBTi one that
    said "target not found": a status a client reads as success, and a checklist
    graded against a payload about nothing."""
    from tests.test_exports_agree_with_reports import HF, _ask
    ids = {"lca": "assessment_id", "epd": "assessment_id", "rics": "assessment_id",
           "pef": "assessment_id", "sbti": "target_id"}
    assert {k for k in BUILDERS if {"assessment_id", "target_id"} & set(_declared(k))
            and _declared(k).get(ids.get(k, "")) is True} == set(ids)
    failures = []
    for key, name in sorted(ids.items()):
        what = name.split("_")[0]
        own = w.values[name]
        for case, hdr, oid in (("another organisation's", HF, own),
                               ("a missing", H, 999999)):
            route, export, check = _ask(w, key, {name: oid}, None, hdr=hdr)
            said = {(r.status_code, r.json().get("detail") if "json" in
                     r.headers.get("content-type", "") else r.text[:60])
                    for r in (route, export, check)}
            if said != {(404, f"{what} not found for this organisation")}:
                failures.append(f"{key} for {case} {name}: {sorted(map(str, said))}")
        if _ask(w, key, {name: own}, None, hdr=H)[0].status_code != 200:
            failures.append(f"{key}: the owner's own {name} is refused")
    assert failures == [], "\n".join(failures)


# Every input a builder refuses, with values it must refuse. Written out, not read from
# the builders: a table derived from their source shrinks with the gate it should catch.
_REFUSED = {
    ("secr", "intensity_denominator"): ("nan", "inf", "0", "-1"),
    ("gri", "intensity_denominator"): ("nan", "inf", "0", "-1"),
    ("gri", "intensity_denominator_period_days"): ("0", "-1"),
    ("cdp", "intensity_denominator"): ("nan", "inf", "0", "-1"),
    ("ecovadis", "intensity_denominator"): ("nan", "inf", "0", "-1"),
    ("esrs_e1", "net_revenue_millions"): ("nan", "inf", "0", "-1"),
    ("sfdr_pai", "portfolio_value_millions"): ("nan", "inf", "0", "-1"),
    ("iso_14064_2", "leakage_tco2e"): ("nan", "inf", "-inf"),
    ("neutrality", "basis"): ("both", ""),
    ("ets_mrv", "scheme"): ("EU-ETS", ""),
}


def test_every_input_a_builder_refuses_is_refused_on_all_three(w):  # noqa: F811
    """Each refusal lives in the report's builder, the one place its route, export and
    checklist share. Agreement alone would pass if a builder stopped refusing (all three
    would file the same document over a NaN), so each refusal is pinned: a 400 that
    names the input, on all three."""
    import inspect
    import re
    from tests.test_exports_agree_with_reports import _ask
    gated = {(k, n) for k, fn in BUILDERS.items() for n in re.findall(
        r'(?:require_finite_positive|require_one_of)\(a\["(\w+)"\]', inspect.getsource(fn))}
    assert gated and gated <= set(_REFUSED), sorted(gated - set(_REFUSED))
    failures = []
    for (key, name), bad in sorted(_REFUSED.items()):
        full = {n: w.values[n] for n in _declared(key)}
        for value in bad:
            said = {(r.status_code, name in r.text)
                    for r in _ask(w, key, {**full, name: value}, None, hdr=H)}
            if said != {(400, True)}:
                failures.append(f"{key}.{name}={value!r}: {sorted(said)}")
    assert failures == [], "\n".join(failures)


def test_the_esos_checklist_grades_the_total_by_what_it_totals(db):
    """ESOS assesses TOTAL energy consumption. Its checklist's platform rows read the
    total, and a "95% of total" row from a field the report stopped publishing when
    its share was renamed for the denominator it uses: always MISSING, so no ESOS
    checklist was ever data-complete. Which areas are significant is the preparer's
    finding (the platform knows kWh by carrier, not by area: see THRESHOLDS in
    compliance.py), so it is a preparer row. That leaves the total, which is published
    with a blocker when carriers are omitted; graded "present" there, the checklist
    would call a figure the report refuses to call the total complete."""
    from app.reports.compliance import evaluate
    from app.reports.compliance_extra import esos_report
    from tests.test_unknown_never_zero import _energy_org
    graded = {}
    for omitted in (False, True):
        org, run = _energy_org(db, with_omitted_carrier=omitted)
        payload = esos_report(db, org.id, run_id=run.id)
        assert bool(payload["carriers_omitted"]) is omitted
        check = evaluate("esos", payload)
        graded[omitted] = (sorted((f["source"], f["requirement"], f.get("status"))
                                  for f in check["requirements"]
                                  if "95%" in f["requirement"] or f["source"] == "platform"),
                           check["data_fields_missing"], check["data_complete"])
    areas = "Areas of significant energy consumption (95% of total)"
    total = "Total energy consumption across buildings, transport and processes"
    assert graded[False][:2] == ([("platform", total, "present"),
                                  ("preparer", areas, "preparer_must_supply")], 0)
    assert graded[True] == ([("platform", total, "missing"),
                             ("preparer", areas, "preparer_must_supply")], 1, False)


def _pdf(w, key, query, hdr=H, body=None):
    from tests.test_exports_agree_with_reports import _pdf_text
    send = w.c.post if body else w.c.get
    r = send(f"/export/{key}", params={**query, "format": "pdf"}, headers=hdr,
             **({"json": body} if body else {}))
    assert r.status_code == 200, (key, r.status_code, r.text[:200])
    return _pdf_text(r)


# A report whose verdict is not a disclosure verdict: the key it gives it under, and the
# words its PDF says it in, ready and not. Written out, not read from the renderer's
# OWN_VERDICTS: a table read from it would pass when it lost a report.
_OWN_VERDICT = {
    "assurance_readiness": ("ready", "readyforassurance", "notreadyforassurance"),
    "csddd": ("climate_transition_plan_carbon_inputs_ready", "article22carboninputsready",
              "article22carboninputsnotready"),
}


def _notes(obj):
    """Every `<blockers or warnings key>_note` string beside a non-empty list of them."""
    if isinstance(obj, list):
        return [n for v in obj for n in _notes(v)]
    if not isinstance(obj, dict):
        return []
    return [v for k, v in obj.items() if isinstance(v, str) and v and str(k).endswith(
        ("blockers_note", "warnings_note")) and obj.get(str(k)[:-5])] + [
        n for v in obj.values() for n in _notes(v)]


def test_the_filed_pdf_states_the_report_s_verdict_and_every_reason_it_gives(w):  # noqa: F811
    """The PDF is the document a human files, so it says what the report says.

    Measured before: assurance readiness, whose verdict is `ready`, was stamped the
    neutral INFORMATION REPORT either way and printed none of its checks; with no run,
    CSDDD and TCFD (whose blockers sit in a section) were stamped INFORMATION REPORT
    with no outstanding item; neutrality's "NOT neutral" claim warning and every nested
    warning (SB 253's residual mix, ISO 14064-2's double counting) were never printed;
    a neutrality tolerance of 1e-09 tCO2e printed as 0. The assurance cases include a
    run that fails its checks, so a Checks table that says "Pass" of a failed one shows.

    Then CSDDD, whose verdict is that the carbon INPUTS to an Article 22 plan are ready:
    the PDF stamped DRAFT over a report that said they were, listing as outstanding a
    trajectory blocker the report says does not affect that verdict, and the report's
    note saying so as one more outstanding item; with no such blocker it printed
    INFORMATION REPORT over the verdict."""
    from app.services.filed_document import OWN_VERDICTS, reasons
    from tests.test_exports_agree_with_reports import HF, _ask
    assert set(OWN_VERDICTS) <= set(_OWN_VERDICT), sorted(set(OWN_VERDICTS) - set(_OWN_VERDICT))
    squash = lambda s: "".join(str(s).split()).lower()  # noqa: E731
    failures, judged, verdicts, noted = [], set(), set(), 0
    partial, run, _ = _run_of(w, "kq", "unobtainium")
    sbt = {"run_id": w.r25, "target_id": w.target}
    for key, hdr, query, banner in (
            ("assurance_readiness", H, {"run_id": w.r25}, None),
            ("assurance_readiness", HF, {}, None),
            ("assurance_readiness", partial, {"run_id": run}, None),
            ("csddd", HF, {}, None),
            ("csddd", H, {**sbt, "current_year": 2025}, None),
            ("csddd", H, {**sbt, "current_year": 2020}, None),   # before the base year
            ("tcfd", HF, {}, "draft—notdisclosure-ready"),
            ("neutrality", H, {"run_id": w.r25}, None),
            ("sb253", H, {n: w.values[n] for n in _declared("sb253")}, None),
            ("iso_14064_2", H, {n: w.values[n] for n in _declared("iso_14064_2")}, None)):
        payload = _ask(w, key, query, None, hdr=hdr)[0].json()
        text = _pdf(w, key, query, hdr=hdr)
        case, wrong, ready = f"{key} {query}", ["informationreport"], None
        if key in _OWN_VERDICT:             # "ready…" is inside "not ready…": check both
            field, yes, no = _OWN_VERDICT[key]
            ready = payload.get(field)
            verdicts.add((key, ready))
            banner = yes if ready else no
            wrong = [x for x in (yes, no, "informationreport", "draft—notdisclosure-ready")
                     if x not in banner]
        if banner and (banner not in text or any(x in text for x in wrong)):
            failures.append(f"{case}: banner {banner!r} not printed, or one of {wrong} is")
        # Its blockers are outstanding items only where the verdict is not that it is ready.
        heading = ["outstandingitemsbeforethiscanbefiled", "blockersoutsidethisverdict"]
        if ready is True:
            heading.reverse()
        if reasons(payload)[0] and (heading[0] not in text or heading[1] in text):
            failures.append(f"{case}: its blockers are not printed under {heading[0]!r}")
        for note in _notes(payload):        # a note is printed, and printed as a note
            noted += 1
            if squash(note)[:60] not in text or "blockersnote:" in text or any(
                    note in r for r in reasons(payload)[0]):
                failures.append(f"{case}: the note {note[:60]!r} is not printed as a note")
        for c in payload.get("checks") or []:      # each says whether it passed
            judged.add(bool(c["pass"]))
            said = squash(f"{'Pass' if c['pass'] else 'FAIL'} — {c['detail']}")[:40]
            if said not in text:
                failures.append(f"{key}: check {c['check']!r} is not printed as {said!r}")
        said = [*reasons(payload)[0], *reasons(payload)[1]]
        if not said and not payload.get("checks") and ready is not True:
            failures.append(f"{case}: the case gives no reason to print")
        failures += [f"{key}: does not print {r[:80]!r}" for r in said
                     if squash(r.split(": ", 1)[-1])[:60] not in text]
    tolerance = _ask(w, "neutrality", {"run_id": w.r25}, None)[0].json()
    shown = _pdf(w, "neutrality", {"run_id": w.r25})
    if tolerance["neutrality_tolerance_tco2e"] and "tolerancetco2e0" in shown:
        failures.append(f"neutrality: a tolerance of {tolerance['neutrality_tolerance_tco2e']} "
                        f"printed as 0")
    assert judged == {True, False}, judged     # a passed check and a failed one were read
    assert verdicts == {(k, b) for k in _OWN_VERDICT for b in (True, False)}, verdicts
    assert noted, "no case gave a note beside its blockers"
    assert failures == [], "\n".join(failures)


def test_a_long_unbroken_input_files_as_the_route_answers_it(w):  # noqa: F811
    """A reference string or a narrative with no break in it (a URL, a pasted hash, a
    table row) is wrapped, not refused: the route answered 200 and the PDF a 500."""
    from fastapi.testclient import TestClient
    from app import main as main_mod
    from tests.test_exports_agree_with_reports import _pdf_text
    c = TestClient(main_mod.app, raise_server_exceptions=False)
    query = {n: w.values[n] for n in _declared("tcfd")}
    for n in (3000, 9000):
        q = {**query, "jurisdiction_reference": "Q" * n}
        assert c.get("/reports/tcfd", params=q, headers=H).status_code == 200
        r = c.get("/export/tcfd", params={**q, "format": "pdf"}, headers=H)
        assert r.status_code == 200, (n, r.status_code)
        assert "q" * n in _pdf_text(r)


def _run_of(w, key, category, stale=False):
    """A new organisation (API key `key`) with one activity of `category` and a run over
    it, then, if `stale`, a second activity the run does not include.
    (headers, run id, (total kg, unmapped, mapped))"""
    from app import main as main_mod
    from app.models import ActivityRecord, EmissionFactor, Organisation
    from app.services.calc import compute_co2e
    session = main_mod.app.dependency_overrides[main_mod.get_db]()
    db = next(session)
    try:
        org = Organisation(name=key, api_key_hash=main_mod._hash_key(key))
        db.add(org); db.commit(); db.refresh(org)
        factor = db.query(EmissionFactor).filter(EmissionFactor.category == category).first()
        row = dict(organisation_id=org.id, date="2025-03-01", category=category,
                   subcategory="", description="", quantity=5000.0, unit="kWh", geo="GB",
                   factor_id=factor.id if factor else None)
        db.add(ActivityRecord(**row)); db.commit()
        run = compute_co2e(db, org.id)
        made = run.id, (run.total_co2e, run.unmapped, run.mapped)
        if stale:
            db.add(ActivityRecord(**{**row, "date": "2025-04-01"})); db.commit()
        return ({"X-API-Key": key}, *made)
    finally:
        session.close()


def test_no_neutrality_is_claimed_over_an_incomplete_figure(w):  # noqa: F811
    """Neutrality is the gross figure covered by retired credits, so it can be no more
    complete than that figure. Measured before: a run whose one activity no factor
    matched totalled 0.0 tCO2e at 0% coverage, and neutrality called it neutral, the
    claim supportable, with no blocker, on its route, its export and its checklist,
    where SECR and ISSB S2 block the same run as PARTIAL. Whether credits cover a figure
    that leaves activities out is not known: neutral is null, with the reason."""
    from tests.test_exports_agree_with_reports import _ask
    partial, run, made = _run_of(w, "kp", "unobtainium")  # no factor has the category
    assert made == (0.0, 1, 0)
    stale, then, made = _run_of(w, "ks", "electricity", stale=True)
    assert made[1:] == (0, 1)
    failures = []
    for case, hdr, run_id, basis, why in (
            ("partial", partial, run, "location", ("run is PARTIAL", "1 of its 1 activities")),
            ("partial", partial, run, "market", ("run is PARTIAL", "1 of its 1 activities")),
            ("stale", stale, then, "location", ("run is STALE",))):
        query, case = {"run_id": run_id, "basis": basis}, f"{case} {basis}"
        route, export, check = _ask(w, "neutrality", query, None, hdr=hdr)
        if not route.status_code == export.status_code == check.status_code == 200:
            failures.append(f"{case}: {route.status_code} {export.status_code} "
                            f"{check.status_code}")
            continue
        said = route.json()
        verdicts = {k: said.get(k) for k in ("neutral", "neutral_within_tolerance_only",
                                             "claim_supportable", "iso14068_conformant_claim")}
        if verdicts != {"neutral": None, "neutral_within_tolerance_only": None,
                        "claim_supportable": False, "iso14068_conformant_claim": False}:
            failures.append(f"{case}: {verdicts}")
        blockers = said.get("blockers") or []
        for reason in why:
            if not any(reason in b for b in blockers):
                failures.append(f"{case}: no blocker says {reason!r}: {blockers}")
        if any("NOT neutral" in x for x in said.get("claim_warnings") or []):
            failures.append(f"{case}: called NOT neutral over a figure it cannot judge")
        text = _pdf(w, "neutrality", query, hdr=hdr)
        if "draft—notdisclosure-ready" not in text or "claimsupportableyes" in text:
            failures.append(f"{case}: the PDF files the claim: {text[150:400]}")
    # The control: over a complete run the gate is silent and neutrality is decided.
    complete = _ask(w, "neutrality", {"run_id": w.r25}, None)[0].json()
    if complete.get("blockers") or not isinstance(complete.get("neutral"), bool):
        failures.append(f"the complete run: {complete.get('blockers')} "
                        f"neutral={complete.get('neutral')!r}")
    assert failures == [], "\n".join(failures)


def _integer_inputs(key):
    """The inputs `key`'s route reads as an integer: "7" parses to the int 7."""
    from fastapi.dependencies.utils import request_params_to_args
    from tests.test_exports_agree_with_reports import _fields as declared, _report_route
    found = []
    for f in declared(_report_route(key)):
        values, errors = request_params_to_args([f], {f.name: "7"})
        if not errors and type(values[f.name]) is int:
            found.append(f.name)
    return found


def test_an_integer_the_database_cannot_hold_is_refused_as_input(w):  # noqa: F811
    """Measured before: 2**63 as a run, a target, an assessment or a year answered 500 on
    every report's route, export and checklist. SQLite's INTEGER is a signed 64-bit one,
    and its driver raised OverflowError binding a wider value into the query. An input
    no row can hold is an input out of range: a 422 naming it, as for any other, on all
    three; the widest value the column holds is still answered."""
    from fastapi.testclient import TestClient
    from app import main as main_mod
    from tests.test_exports_agree_with_reports import _ask

    class Quiet:                    # a 500 is an answer to read here, not an exception
        c = TestClient(main_mod.app, raise_server_exceptions=False)

    failures, inputs = [], set()
    for key in sorted(BUILDERS):
        full = {n: w.values[n] for n in _declared(key)}
        for name in _integer_inputs(key):
            inputs.add((key, name))
            for value in (2 ** 63, -(2 ** 63) - 1, 2 ** 63 - 1):
                said = [(r.status_code, [n for _, n in _fields(r)] if r.status_code == 422
                         else None) for r in _ask(Quiet, key, {**full, name: value}, None)]
                if value == 2 ** 63 - 1:
                    if any(status == 500 for status, _ in said):
                        failures.append(f"{key}.{name}={value}: {said}")
                elif said != [(422, [name])] * 3:
                    failures.append(f"{key}.{name}={value}: {said}")
    assert len(inputs) >= 38 and {"run_id", "assessment_id", "target_id", "year",
                                  "reporting_year", "fx_year"} <= {n for _, n in inputs}, inputs
    assert failures == [], "\n".join(failures)
