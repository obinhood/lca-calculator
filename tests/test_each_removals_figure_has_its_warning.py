"""What a restated year leaves out of its removals stands beside each figure it prints of them.

The warning that a restated year does not hold the filed year's removals stood in one block
of a report and the figures in others. Measured on a7d08f05, over a restated year with 5 t
of its own that lacks the filed year's: the ESRS E1 PDF printed "inventory removals tco2e 5"
and "net of removals tco2e 13.316" under DISCLOSURE-READY and no warning, because it stood
in E1-7, which a PDF does not print. And between the carry and the next run, /results/summary
and CSDDD printed null removals and no note: the period held the records by then, and the
warning asked the period only, not what the run counts.

Which reports print a removals figure is measured, not listed: one more run of the year with
another amount removed, and every figure that moved by the difference is one. Both databases.
"""
import csv
import io

import pytest
from pypdf import PdfReader

from app.reports.export import BUILDERS, _flatten
from tests.refusal_cases_util import compute, names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import freeze, year_of
from tests.test_a_restated_year_says_which_removals_it_lacks import restated
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_exports_agree_with_reports import _VALUES, _declared, _report_route
from tests.test_removals_carried_to_a_restated_year import (NET, carry, filed_year, removal,
                                                            stated)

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


def test_a_run_of_before_the_carry_says_it_counts_none_of_them(live):  # noqa: F811
    """Carried, the 7 t and the reversal are in the period and in no run: null in each report.
    Each names the run to compute, and that one gives 12.316 t after removals."""
    o = filed_year(live)
    o.target = None
    second, run = restated(o)
    o.ok(carry(o, second))
    said = in_json_of_the_figures(o, run)
    (text,) = set(said.values())
    assert text == (
        f"reporting period {second} restates period {o.p}, which is frozen, and period {second} "
        f"holds 2 removals of 7.0 t and 1 reversal of 1.0 t of the restated year that run #{run} "
        f"was computed without: no figure of run #{run} counts them. Recompute the run (POST "
        f"/calculate/run with reporting_period_id={second} and gwp_set=AR6)"), text
    names_only_routes(text)
    last = compute(o, text)
    assert stated(o, last) == NET
    assert set(in_json_of_the_figures(o, last).values()) == {None}
    # The run of before is still short of them, and now there is one to use in its place.
    (text,) = set(in_json_of_the_figures(o, run).values())
    assert f"counts them. Run #{last} is a sound, current recomputation" in text, text


def in_json_of_the_figures(o, run):
    """{report: its warning} of those the first test finds to print a removals figure."""
    s2 = o.report("issb_s2", run_id=run)
    (tcfd,) = [d["ghg_emissions_tco2e"] for p in o.report("tcfd", run_id=run)["pillars"]
               for d in p["recommended_disclosures"] if "ghg_emissions_tco2e" in d]
    e1 = o.report("esrs_e1", run_id=run, net_revenue_millions=10, revenue_period_days=365)
    at = {"removals": o.report("removals", run_id=run),
          "summary": o.ok(o.get("/results/summary", run_id=run)),
          "issb_s2": s2["ghg_emissions_tco2e"], "tcfd": tcfd,
          "csddd": o.report("csddd", run_id=run)["article_22_carbon_inputs"]["ghg_inventory"][
              "ghg_emissions_tco2e"],
          "e1_6": e1["e1_6_gross_ghg_emissions_tco2e"],
          "e1_7": e1["e1_7_removals_and_credits"]["inventory_removals"]}
    return {k: told(v) for k, v in at.items()}


def test_some_carried_and_some_not_are_told_apart(live):  # noqa: F811
    """The 2 t typed in since the run, the 5 t and its reversal not there: both are said, the
    carry brings the two, and the run after it counts the three."""
    o = filed_year(live)
    second, run = restated(o)
    removal(o, second, 2, method="biochar")
    (text,) = set(in_json_of_the_figures(o, run).values())
    assert (f"holds 1 removal of 5.0 t and 1 reversal of 1.0 t that period {second} does not; "
            f"and period {second} holds 1 removal of 2.0 t of the restated year that run #{run} "
            f"was computed without") in text, text
    o.ok(carry(o, second))
    assert stated(o, compute(o, text)) == NET


@pytest.mark.parametrize("what", ["its own", "voided in the filed year", "of after the year"])
def test_what_no_filed_year_removed_or_no_run_counts_is_not_told(live, what):  # noqa: F811
    """A removal of the restated year alone; one the filed year voided since, though its copy
    counts; and one dated after the year ends, which no run of it counts."""
    o = year_of(live)
    o.screen(o.p)
    first = removal(o, o.p, 5, **({"as_of_date": "2026-01-10"} if what.startswith("of") else {}))
    o.run(o.p)
    freeze(o, o.p)
    second, run = restated(o)
    if what == "its own":
        o.ok(o.post(f"/removals/{first}/void", {"reason": "Another landowner's forest."}))
        removal(o, second, 3)
    else:
        o.ok(carry(o, second))
        if what.startswith("voided"):
            o.ok(o.post(f"/removals/{first}/void", {"reason": "Another landowner's forest."}))
    assert set(in_json_of_the_figures(o, run).values()) == {None}
    if what.startswith("of"):
        assert set(in_json_of_the_figures(o, o.run(second)).values()) == {None}
