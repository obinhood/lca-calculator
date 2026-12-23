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
