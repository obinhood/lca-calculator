"""The summary's uncertainty band and the declared classification-chain error.

#127 made the evidence pack say which band includes a declared classification chain's
(crosswalk's) measured error. The summary still published its closed-form band, built
from pedigree alone, with no word about it, and told the reader that the endpoint's
default 'by_factor' interval "is the one to disclose" when that interval leaves the same
term out. ESRS E1, ISSB S2 and SB 253 copy the block wholesale and GRI and CDP cite its
score, so every one of them did the same. On eight cement lines mapped ISIC 2394 -> NAICS
the band is about +/-88%; with the declared chain it is over +/-1200%.

The band itself does not move (no Monte Carlo per report). It now travels with a
disclosure read from the same counts the pack reads.
"""
import io
import json
import pathlib

import pytest

from app.models import EmissionLineItem
from app.reports.export import BUILDERS, build_report, build_with_compliance, to_csv, to_pdf
from app.reports.summary import summary
from app.services.calc import compute_co2e
from app.services.uncertainty import crosswalk_coverage, propagate
from tests.test_crosswalk_propagation import _org
from tests.test_evidence_pack_crosswalk import COUNT_KEYS, _run, _s8

ITER = 2000
# The keys and the note summary.data_quality has always published, in served order.
LEGACY_KEYS = ("has_data", "emissions_weighted_score", "scale", "co2e_by_rating",
               "approx_ci95_low", "approx_ci95_high", "uncertainty_note",
               "full_propagation")
LEGACY_NOTE = ("This band equals that endpoint's 'perfect' correlation bound. Its "
               "headline 'by_factor' interval is narrower and is the one to disclose.")
LEGACY_ENDPOINT_NOTE = (
    "That closed-form band assumes fully correlated line errors, and under one shared "
    "draw the total is monotone in it — so it IS this payload's 'perfect' bound, and the "
    "two agree to Monte Carlo sampling noise. Disclose the 'by_factor' interval; the "
    "summary band is the conservative outer limit, not a competing estimate.")
# Renderers that copy summary.data_quality whole, and those that cite only its score.
COPIES_BLOCK = ("esrs_e1", "issb_s2", "sb253")
CITES_SCORE = ("gri", "cdp")


def _dq(db, run):
    return summary(db, organisation_id=run.organisation_id, run_id=run.id)["data_quality"]


def _url(run):
    return f"GET /runs/{run.id}/uncertainty?include_crosswalk=true"


def _band_by_hand(db, run):
    """The closed-form band re-derived from the frozen lines, independently of summary."""
    lo = hi = 0.0
    for li in db.query(EmissionLineItem).filter(EmissionLineItem.run_id == run.id,
                                                EmissionLineItem.method == "location"):
        dq = json.loads(li.details).get("data_quality")
        if dq and li.co2e:
            lo += li.co2e * dq["ci95_low_mult"]
            hi += li.co2e * dq["ci95_high_mult"]
    return round(lo, 4), round(hi, 4)


def _unquantifiable_run(db):
    return _run(db, chained=4, chain=[{"from_scheme": "ISIC", "from_code": "nope",
                                       "to_scheme": "NAICS"}])


# --- the summary ------------------------------------------------------------------

def test_the_summary_band_carries_the_crosswalk_disclosure(db):
    run = _run(db, chained=8)
    xw = _dq(db, run)["crosswalk"]
    assert xw["status"] == "quantified"
    assert xw["band_includes_crosswalk"] is False
    assert "pedigree only" in xw["statement"]
    assert xw["band_with_crosswalk"] == _url(run)
    assert _url(run) in xw["statement"]
    cov = crosswalk_coverage(db, run.id, "location")
    for key in COUNT_KEYS:
        assert xw["chain_coverage"][key] == cov[key], key
    assert xw["chain_coverage"]["lines_with_quantified_chain"] == 8
    assert "8 of 8 line(s) (100.0% of line CO2e)" in xw["statement"]

    # The band it points at is MEASURED to include the term this one leaves out.
    off = propagate(db, run.id, iterations=ITER)["interval"]["relative_half_width_pct"]
    on = propagate(db, run.id, iterations=ITER,
                   include_crosswalk=True)["interval"]["relative_half_width_pct"]
    assert on > 5 * off, (off, on)


def test_lines_without_a_chain_are_named_beside_the_quantified_ones(db):
    run = _run(db, chained=5, plain=3)
    xw = _dq(db, run)["crosswalk"]
    share = xw["chain_coverage"]["share_of_line_co2e_pct"]
    assert xw["status"] == "quantified"
    assert f"5 of 8 line(s) ({share['quantified_chain']}% of line CO2e)" in xw["statement"]
    assert (f"3 line(s) ({share['no_declared_chain']}% of line CO2e) declare no chain"
            in xw["statement"])
    assert "unquantified, not absent" in xw["statement"]


@pytest.mark.parametrize("case", ["quantified", "declared_no_measured_variance",
                                  "none_declared", "not_determined"])
def test_the_summary_and_the_evidence_pack_never_disagree(db, case):
    run = {"quantified": lambda: _run(db, chained=5, plain=3),
           "declared_no_measured_variance": lambda: _unquantifiable_run(db),
           "none_declared": lambda: _run(db, chained=0, plain=4),
           "not_determined": lambda: compute_co2e(db, _org(db).id)}[case]()
    ours, pack = _dq(db, run)["crosswalk"], _s8(db, run)["crosswalk"]
    assert ours["status"] == pack["status"] == case
    assert ours["chain_coverage"] == pack["chain_coverage"]


def test_an_unquantifiable_chain_is_disclosed_as_unknown_not_zero(db):
    xw = _dq(db, _unquantifiable_run(db))["crosswalk"]
    assert xw["status"] == "declared_no_measured_variance"
    assert xw["band_with_crosswalk"] is None
    assert "could not be quantified" in xw["statement"]
    assert "unknown, not zero" in xw["statement"]


# --- the note that named the interval to disclose ----------------------------------

def test_the_note_never_steers_to_an_interval_missing_a_quantified_term(db):
    run = _run(db, chained=8)
    rel = _dq(db, run)["full_propagation"]["relationship"]
    assert "is the one to disclose" not in rel
    assert "WITHOUT include_crosswalk" in rel
    assert f"Disclose instead the 'by_factor' interval of {_url(run)}" in rel


def test_the_endpoint_does_not_call_the_summary_band_its_outer_limit(db):
    """The summary now sends the reader to include_crosswalk=true. That payload said the
    summary band IS its 'perfect' bound and its conservative outer limit; measured, the
    perfect bound with the chain is many times wider."""
    run = _run(db, chained=8)
    dq = _dq(db, run)
    on = propagate(db, run.id, iterations=ITER, include_crosswalk=True)
    assert on["correlation_bounds"]["perfect"]["high"] > 3 * dq["approx_ci95_high"]
    rel = on["reconciles_with"]["relationship"]
    assert "IS this payload's 'perfect' bound" not in rel
    assert "outer limit, not" not in rel
    assert "NOT this payload's 'perfect' bound" in rel

    off = propagate(db, run.id, iterations=ITER)["reconciles_with"]["relationship"]
    assert "include_crosswalk=true" in off and "8 line(s)" in off


# --- positive controls: nothing that existed moves -----------------------------------

def test_a_run_without_chains_keeps_every_existing_figure_byte_identical(db):
    """POSITIVE CONTROL: green before the fix and after."""
    run = _run(db, chained=0, plain=6)
    dq = _dq(db, run)
    assert tuple(dq)[:len(LEGACY_KEYS)] == LEGACY_KEYS
    assert (dq["approx_ci95_low"], dq["approx_ci95_high"]) == _band_by_hand(db, run)
    assert dq["full_propagation"] == {"endpoint": "/runs/{run_id}/uncertainty",
                                      "relationship": LEGACY_NOTE}
    for key in COPIES_BLOCK + CITES_SCORE:
        method = _methodology(build_report(db, run.organisation_id, key,
                                           {"run_id": str(run.id)}))
        assert "crosswalk" not in method and "classification" not in method, key
    endpoint = propagate(db, run.id, iterations=ITER, include_crosswalk=True)
    assert endpoint["reconciles_with"]["relationship"] == LEGACY_ENDPOINT_NOTE


def test_a_run_without_chains_says_so_without_reading_it_as_no_error(db):
    xw = _dq(db, _run(db, chained=0, plain=6))["crosswalk"]
    assert xw["status"] == "none_declared"
    assert xw["band_with_crosswalk"] is None
    assert xw["chain_coverage"]["lines_without_a_declared_chain"] == 6
    assert "pedigree only" in xw["statement"]
    assert "unquantified, not absent" in xw["statement"]


def test_a_chained_run_keeps_its_band_figures(db):
    """The fix adds words, never a draw: the chained run's band is still the closed form."""
    run = _run(db, chained=5, plain=3)
    dq = _dq(db, run)
    assert tuple(dq)[:len(LEGACY_KEYS)] == LEGACY_KEYS
    assert (dq["approx_ci95_low"], dq["approx_ci95_high"]) == _band_by_hand(db, run)
    assert dq["full_propagation"]["endpoint"] == "/runs/{run_id}/uncertainty"


def test_a_run_with_no_lines_is_not_determined_never_none_declared(db):
    run = compute_co2e(db, _org(db).id)
    dq = _dq(db, run)
    assert (dq["has_data"], dq["approx_ci95_low"], dq["approx_ci95_high"]) == (False, None, None)
    assert dq["full_propagation"]["relationship"] == LEGACY_NOTE
    xw = dq["crosswalk"]
    assert xw["status"] == "not_determined"
    assert xw["chain_coverage"] is None and xw["band_with_crosswalk"] is None
    assert "could not be determined" in xw["statement"]
    assert "No line in this run declares" not in xw["statement"]


# --- every renderer built on the block -------------------------------------------------

def _methodology(r):
    return r.get("methodology_statement") or r["methodology"]


@pytest.mark.parametrize("key", COPIES_BLOCK + CITES_SCORE)
def test_each_framework_carries_the_disclosure_for_a_chained_run(db, key):
    run = _run(db, chained=5, plain=3)
    r = build_with_compliance(db, run.organisation_id, key, {"run_id": str(run.id)})
    block = (r["data_quality"]["crosswalk"] if key in COPIES_BLOCK
             else r["data_quality_crosswalk"])
    assert block == _dq(db, run)["crosswalk"]
    assert block["status"] == "quantified"
    assert _url(run) in _methodology(r)
    assert "exclude classification-chain (crosswalk) error" in _methodology(r)

    rows = to_csv(r)
    assert "crosswalk,status,quantified" in rows or ",crosswalk.status,quantified" in rows
    assert _url(run) in rows

    pdf = to_pdf(r, framework_label=key, organisation="Cement",
                 generated_at="2027-01-01T00:00:00+00:00")
    from pypdf import PdfReader
    text = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert "include_crosswalk=true" in text.replace("\n", "")


def test_no_renderer_shows_the_band_without_the_disclosure(db):
    """Measured, not named: build EVERY exportable report for a chained run and find the
    band by its figure. Each payload that prints it must say what it leaves out. The
    builders that refuse here (no assessment or target id) are pinned, so a new one
    that refuses is seen rather than silently skipped.

    The years are the ones CBAM's and the EU Taxonomy's routes require: a builder reads
    its inputs with its route's declaration, so it no longer invents them (it used to
    default to these same two years)."""
    run = _run(db, chained=5, plain=3)
    band = str(_dq(db, run)["approx_ci95_high"])
    showing, refused = [], set()
    for key in sorted(BUILDERS):
        try:
            r = build_report(db, run.organisation_id, key,
                             {"run_id": str(run.id), "year": "2026", "reporting_year": "2025"})
        except (ValueError, KeyError):
            refused.add(key)
            continue
        if band in json.dumps(r, default=str):
            showing.append(key)
            assert r["data_quality"]["crosswalk"]["status"] == "quantified", key
            assert _url(run) in _methodology(r), key
    assert refused == {"lca", "sbti", "epd", "rics", "pef"}
    assert sorted(showing) == sorted(COPIES_BLOCK)


def test_the_dashboard_prints_the_disclosure_beside_the_band():
    src = pathlib.Path("frontend/src/components/Dashboard.tsx").read_text()
    at = src.index("dq.approx_ci95_high")
    assert "dq.crosswalk" in src[at - 600:at + 600]
