"""What a restated year leaves out of its removals stands beside each figure it prints of them.

The warning that a restated year does not hold the filed year's removals stood in one block
of a report and the figures in others. Measured on a7d08f05, over a restated year with 5 t
of its own that lacks the filed year's: the ESRS E1 PDF printed "inventory removals tco2e 5"
and "net of removals tco2e 13.316" under DISCLOSURE-READY and no warning, because it stood
in E1-7, which a PDF does not print.

Which reports print a removals figure is measured, not listed: one more run of the year with
another amount removed, and every figure that moved by the difference is one. Both databases.
"""
import csv
import io

import pytest
from pypdf import PdfReader

from app.reports.export import BUILDERS, _flatten
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_says_which_removals_it_lacks import restated
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_exports_agree_with_reports import _VALUES, _declared, _report_route
from tests.test_removals_carried_to_a_restated_year import filed_year, removal

KEY = "removals_not_carried_warning"
# An assessment's own reports are of a product and of no reporting run.
OF_A_RUN = sorted(k for k in BUILDERS if "assessment_id" not in _declared(k))


def asked(o, key, run):
    ids = {"run_id": run, "current_run_id": run, "project_run_id": run,
           "baseline_run_id": o.filed, "target_id": o.target}
    return {n: v for n, v in {**_VALUES, **ids}.items() if n in _declared(key)}


def in_json(o, run):
    """{report: its JSON}, the results summary with them."""
    said = {k: o.ok(o.get(_report_route(k).path, **asked(o, k, run))) for k in OF_A_RUN}
    return {**said, "summary": o.ok(o.get("/results/summary", run_id=run))}


def leaves(at, path=(), over=()):
    """(path, value, the objects it stands in, the nearest first) of each value."""
    if isinstance(at, (dict, list)):
        for k, v in at.items() if isinstance(at, dict) else enumerate(at):
            yield from leaves(v, (*path, k), (at, *over) if isinstance(at, dict) else over)
    else:
        yield path, at, over


def told(obj):
    """The warning `obj` itself carries: under its own key, or in its list of warnings."""
    listed = [w for w in obj.get("warnings") or [] if "restates period" in str(w)]
    return obj.get(KEY) or (listed[0] if listed else None)


def in_pdf(o, key, run):
    """The text of the filed document's pages, without its white space."""
    r = o.get(f"/export/{key}", format="pdf", **asked(o, key, run))
    assert r.status_code == 200, r.text[:300]
    return ["".join(p.extract_text().split()) for p in PdfReader(io.BytesIO(r.content)).pages]


def in_csv(o, key, run):
    r = o.get(f"/export/{key}", format="csv", **asked(o, key, run))
    assert r.status_code == 200, r.text[:300]
    return list(csv.reader(io.StringIO(r.text)))


@pytest.fixture
def lacking(live):  # noqa: F811
    """A year that restates one of 7 t removed and 1 t re-emitted, and holds 0.7317 t of its
    own; and what each report says of it before and after that is put right to 2.1519 t."""
    o = filed_year(live)
    o.target = o.ok(o.post("/targets", name="SBT", target_type="near_term", base_run_id=o.filed,
                           base_year=2025, target_year=2030, target_reduction_pct=0.42,
                           scope_coverage="1+2"))["id"]
    o.second, _ = restated(o)
    own = removal(o, o.second, 0.7317, method="soil_carbon")
    o.before = in_json(o, o.run(o.second))
    o.ok(o.post(f"/removals/{own}/void", {"reason": "Read from the wrong plot."}))
    removal(o, o.second, 2.1519, method="soil_carbon")
    o.last = o.run(o.second)
    o.after = in_json(o, o.last)
    return o


def moved(o, key):
    """(path, the objects it stands in) of each figure of the report that is of the removals:
    1.4202 t more removed moved it by as much, in tonnes or in kilograms."""
    was = {p: v for p, v, _ in leaves(o.before[key])}
    out = []
    for path, now, over in leaves(o.after[key]):
        then = was.get(path)
        if isinstance(now, float) and isinstance(then, float) and any(
                abs(abs(now - then) - by) < by * 1e-6 for by in (1.4202, 1420.2)):
            out.append((path, over))
    return out


def test_every_removals_figure_stands_beside_the_warning(lacking):
    o = lacking
    figures = {k: moved(o, k) for k in o.after}
    print_one = {k for k, found in figures.items() if found}
    assert print_one == {"removals", "esrs_e1", "issb_s2", "tcfd", "csddd", "summary"}
    text = told(o.after["removals"])
    assert text and f"that period {o.second} does not" in text, text

    for key in sorted(print_one):
        for path, over in figures[key]:
            # Its own object says it, or the one that holds that: E1-6 is not told by E1-7.
            # The summary's worked calculations restate the figures it gives at its top.
            near = over[-1:] if "derivations" in path else over[:2]
            assert text in [told(x) for x in near], (key, path)
    # Nowhere else, and once in each object that has it.
    says = {k: [p for p, v, _ in leaves(r) if v == text] for k, r in o.after.items()}
    assert {k: len(v) for k, v in says.items() if v} == {
        "removals": 1, "esrs_e1": 2, "issb_s2": 1, "tcfd": 1, "csddd": 1, "summary": 1}, says


def test_the_filed_documents_carry_it_once(lacking):
    """The CSV has a row for each place the JSON has it, among the rows of the figures there.
    The PDF has it once, under Warnings, ahead of every figure it prints."""
    o = lacking
    text = told(o.after["removals"])
    flat = "".join(text.split())
    for key in OF_A_RUN:
        report = o.after[key]
        rows = [r for r in in_csv(o, key, o.last) if r[2] == text]
        there = [p for p, v in _flatten(report) if v == text]
        assert [r[0] for r in rows] == [p.partition(".")[0] for p in there], key
        pages = "".join(in_pdf(o, key, o.last))
        assert pages.count(flat) == (1 if there else 0), key
        if there:
            assert pages.index("Warnings") < pages.index(flat), key
            figure = pages.find("2.1519"), pages.find("2,151.9")
            assert all(at == -1 or at > pages.index(flat) for at in figure), (key, figure)


def test_the_two_documents_that_print_a_removals_figure_warn_on_the_page_of_the_verdict(lacking):
    """Of the five reports the ESRS E1 and removals PDFs alone print the figure."""
    o = lacking
    flat = "".join(told(o.after["removals"]).split())
    printing = {}
    for key in OF_A_RUN:
        pages = in_pdf(o, key, o.last)
        if any("2.1519" in p or "2,151.9" in p for p in pages):
            printing[key] = [n for n, p in enumerate(pages, 1) if "DISCLOSURE-READY" in p and (
                flat[:200] in p)]
    assert printing == {"esrs_e1": [1], "removals": [1]}
