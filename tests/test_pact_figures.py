"""The rules services/pact_figures applies to a footprint's numbers, case by case.

The journey through the app is pinned in tests/test_pact_footprint_as_specified.py; these
are the gate's own edges, each beside the control that differs from it in one cause.
"""
import pytest

from app.services.pact_figures import factor_figures, gwp_vintage, vintage_year


def _pcf(**over):
    pcf = {"declaredUnitAmount": "1", "pcfExcludingBiogenicUptake": "10",
           "fossilGhgEmissions": "10"}
    pcf.update(over)
    return {k: v for k, v in pcf.items() if v is not None}


def test_a_figure_with_no_fossil_emissions_to_check_it_against_is_refused():
    """Nothing shows the figure nets no removal it does not declare: unknown is not a yes."""
    assert factor_figures(_pcf())["value"] == pytest.approx(10.0)            # control
    out = factor_figures(_pcf(fossilGhgEmissions=None))
    assert out["value"] is None
    assert any("fossilGhgEmissions" in p for p in out["problems"]), out


@pytest.mark.parametrize("included,refused", [(True, False), (False, True), (None, True)])
def test_ccs_capture_counts_against_the_fossil_floor_only_when_declared_netted(included,
                                                                           refused):
    """fossil 10, CCS capture -4, figure 6: 6 + 4 = 10 holds the fossil emissions only if
    the document says the capture is netted in (ccsTechnologicalCO2CaptureIncluded)."""
    out = factor_figures(_pcf(pcfExcludingBiogenicUptake="6", ccsTechnologicalCO2Capture="-4",
                              ccsTechnologicalCO2CaptureIncluded=included))
    assert (out["value"] is None) is refused, out
    if not refused:
        assert out["value"] == pytest.approx(6.0)       # captured, never emitted: not added


def test_a_figure_too_large_to_hold_is_not_a_factor():
    """'1e999' reads as a decimal, and as infinity once it is a float."""
    assert factor_figures(_pcf(pcfExcludingBiogenicUptake="1e99",
                               fossilGhgEmissions="1e99"))["value"] == pytest.approx(1e99)
    out = factor_figures(_pcf(pcfExcludingBiogenicUptake="1e999", fossilGhgEmissions="1"))
    assert out["value"] is None and out["problems"], out


def test_the_tolerance_is_the_published_precision():
    """fossil 41.2 against a figure of 41.0: 41.0 + 0.1 + 0.1 = 41.2 holds it; 40.9 does
    not."""
    assert factor_figures(_pcf(pcfExcludingBiogenicUptake="41.0",
                               fossilGhgEmissions="41.2"))["value"] == pytest.approx(41.0)
    assert factor_figures(_pcf(pcfExcludingBiogenicUptake="40.9",
                               fossilGhgEmissions="41.2"))["value"] is None


@pytest.mark.parametrize("end,year", [("2025-01-01", 2024), ("2025-01-01T00:00:00-05:00", 2024),
                                      ("2025-01-01T05:00:00Z", 2025), ("2025-13-01", None),
                                      ("soon", None), (None, None)])
def test_the_vintage_year_reads_the_wall_clock_the_period_was_written_on(end, year):
    assert vintage_year(end) == year


@pytest.mark.parametrize("listed,gwp", [(["ar6"], "AR6"), ([" AR5 "], "AR5"),
                                        (["AR6", "ar6"], "AR6"), ([], None), ("AR6", None),
                                        (["AR6", 6], None)])
def test_one_vintage_however_it_is_written(listed, gwp):
    assert gwp_vintage(listed)[0] == gwp
