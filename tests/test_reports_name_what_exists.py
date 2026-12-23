"""What a report names exists: the input a blocker asks for, the field a checklist reads.

"X is required" is an instruction, and a remedy the product prints must be one the API
takes; a checklist row is a reading of the route's payload, and a field the payload does
not have reads as MISSING whatever the route reports. Measured on the tree this was
fixed on:

    esrs_e1   "intensity_denominator_period_days is required alongside
              intensity_denominator": the ESRS E1 route takes neither. Its inputs are
              revenue_period_days and net_revenue_millions, so a caller who did what the
              blocker said changed nothing.
    ecovadis  the same sentence, and the route did not take the period under any name:
              a report given a denominator could never be ready.
    cdp       the SPA's form never offered the period the C6.10 blocker asks for, so a
              report generated from the page was blocked on an input it could not send.
    removals  the checklist read `inventory_removals_tco2e`, a field of ESRS E1's payload,
              and said the removals were missing beside a report that gave them.

Every report is asked bare, with every input, and with each input left out in turn; every
blocker it answers with, at any depth, is read for the inputs it names.
"""
import re
from urllib.parse import parse_qsl, urlsplit

from app.reports.compliance import _resolve
from app.reports.compliance_requirements import requirements_for
from app.reports.export import BUILDERS
from app.services.report_narrative import narrative_keys
from tests.test_exports_agree_with_reports import H, _ask, _declared, w  # noqa: F401

_IDENTIFIER = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b")


def _inputs_anywhere():
    """Every input any report takes, by the name it takes it: a word in a blocker is read
    as a remedy only if it is one of these."""
    names = set()
    for key in BUILDERS:
        names |= set(_declared(key)) | set(narrative_keys(key))
    return names


def _blockers(obj, inside=False):
    """Every string in a list held under a key naming blockers, at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _blockers(v, inside or "blocker" in k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _blockers(v, inside)
    elif isinstance(obj, str) and inside:
        yield obj


def _unaccepted(payload, accepted, anywhere):
    return {(n, b[:140]) for b in _blockers(payload)
            for n in _IDENTIFIER.findall(b) if n in anywhere and n not in accepted}


def test_every_input_a_blocker_names_is_one_its_route_takes(w):  # noqa: F811
    anywhere = _inputs_anywhere()
    failures, named = [], 0
    for key in sorted(BUILDERS):
        accepted = set(_declared(key)) | set(narrative_keys(key))
        full = {n: w.values[n] for n in _declared(key)}
        bare = {n: v for n, v in full.items() if _declared(key)[n] or n == "run_id"}
        asks = [bare, full] + [{k: v for k, v in full.items() if k != n}
                               for n in full if n != "assessment_id"]
        for query in asks:
            r = _ask(w, key, query, None)[0]
            if r.status_code != 200:
                continue
            named += sum(1 for b in _blockers(r.json()) for n in _IDENTIFIER.findall(b)
                         if n in anywhere)
            failures += [f"{key}: names {n!r} — {b}"
                         for n, b in _unaccepted(r.json(), accepted, anywhere)]
    assert named >= 20, named            # the guard: blockers were read, and named inputs
    assert failures == [], "\n".join(sorted(set(failures)))


def test_every_input_a_blocker_names_is_one_the_form_offers(w):  # noqa: F811
    """The page's own requests, with its defaults: an input a blocker asks for must be a
    field of the form, or an id the page sends itself."""
    from tests.test_spa_report_requests import _record
    typed = {"sbti": {"target_id": str(w.target)}, "csddd": {"target_id": str(w.target)},
             "iso_14064_2": {"baseline_run_id": str(w.r24), "project_run_id": str(w.r25)}}
    cases = _record({"baseUrl": "http://testserver", "apiKey": "ka", "runId": w.r25,
                     "assessmentId": str(w.assessment),
                     "cases": [{"key": k, "vals": typed.get(k, {})} for k in sorted(BUILDERS)]})
    anywhere = _inputs_anywhere()
    failures = []
    for case in cases:
        call, = [c for c in case["calls"] if c["action"] == "report"]
        req, = call["requests"]
        r = w.c.request(req["method"], req["url"], headers=req["headers"],
                        content=req["body"])
        assert r.status_code == 200, (case["key"], r.text[:200])
        url = urlsplit(req["url"])
        offered = set(case["params"]) | {k for k, _ in parse_qsl(url.query)}
        if url.path != case["path"]:             # the page put the assessment in the path
            offered.add("assessment_id")
        failures += [f"{case['key']}: names {n!r}, which the form does not offer — {b}"
                     for n, b in _unaccepted(r.json(), offered, anywhere)]
    assert failures == [], "\n".join(sorted(set(failures)))



# Stale since the ESOS share was renamed `share_of_reported_carriers_pct` for the
# denominator it uses. Pointing the row at that field would count a share over a total
# the engine knows is short as "present", so which field (if any) shows the areas of
# significant consumption is a decision, not a rename. Held here so it cannot rot: the
# test fails when the path starts to resolve.
_UNDECIDED = {("esos", "significant_energy_use_pct")}


def _structure(v):
    """The payload with every value present, so a path resolves iff its field exists."""
    if isinstance(v, dict):
        return {k: _structure(x) for k, x in v.items()} or {"": 0}
    if isinstance(v, list):
        return [_structure(x) for x in v] or [0]
    return 0 if v is None or v is False or v == "" else v


def test_every_field_a_checklist_reads_is_one_its_route_reports(w):  # noqa: F811
    """With data behind every report (a nature site for TNFD), each platform row of each
    checklist names a field of that report's own payload, bare or with every input."""
    site = w.c.post("/nature/sites", headers=H, params={"name": "Mill", "area_hectares": 2.0})
    assert site.status_code == 200, site.text
    absent, read = set(), 0
    for key in sorted(BUILDERS):
        full = {n: w.values[n] for n in _declared(key)}
        bare = {n: v for n, v in full.items() if _declared(key)[n] or n == "run_id"}
        payloads = [r.json() for r in (_ask(w, key, q, None)[0] for q in (bare, full))
                    if r.status_code == 200]
        assert payloads, key
        for req in requirements_for(key, period_start=None) or []:
            if req["source"] != "platform":
                continue
            read += 1
            if not any(_resolve(_structure(p), req["path"]) is not None for p in payloads):
                absent.add((key, req["path"]))
    assert read >= 40, read               # the guard: the checklists were read
    assert absent - _UNDECIDED == set()
    assert _UNDECIDED <= absent, "an undecided row now resolves: decide it and drop it here"
