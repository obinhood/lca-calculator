"""The rules services/pact_figures applies to a footprint's numbers, case by case.

The journey through the app is pinned in tests/test_pact_footprint_as_specified.py; these
are the gate's own edges, each beside the control that differs from it in one cause.
"""
from decimal import ROUND_HALF_EVEN, Decimal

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


@pytest.mark.parametrize("fossil,figure,refused", [
    # Whole units: each figure is within 0.5 of its unrounded value, so the figure can trail
    # the fossil emissions by 0.5 + 0.5 = 1 at most. 8 is 2 short of 10: netting; 9 is not.
    ("10", "8", True), ("10", "9", False),
    # One decimal: 0.05 + 0.05 = 0.1 at most. 41.0 is 0.2 short of 41.2; 41.1 is 0.1.
    ("41.2", "41.0", True), ("41.2", "41.1", False),
    # Each figure at its own precision: 0.05 + 0.5 = 0.55. 2 is 1 short of 3.0 and 3 is
    # 0.6 short of 3.6: netting. 3 is 0.4 short of 3.4: rounding.
    ("3.0", "2", True), ("3.6", "3", True), ("3.4", "3", False),
    # An exponent is a spelling, not a precision: 1E+1 and 1e1 are 10, read to the unit as
    # 10 is. Read from the exponent they allowed 10 + 1 = 11 of netting.
    ("1E+1", "6", True), ("1e1", "1", True), ("1E+1", "9", False),
])
def test_the_tolerance_is_half_a_unit_in_the_last_place_of_each_figure(fossil, figure,
                                                                       refused):
    out = factor_figures(_pcf(pcfExcludingBiogenicUptake=figure, fossilGhgEmissions=fossil))
    assert (out["value"] is None) is refused, out
    if not refused:
        assert out["value"] == pytest.approx(float(figure))


def test_a_document_rounded_honestly_to_the_bound_is_not_refused():
    """The bound is reached, not only approached. Unrounded: fossil 15.5 and removals of
    -2.5 and -2.5, so pcfExcludingBiogenicUptake is 15.5 - 2.5 - 2.5 = 10.5 and nets
    nothing it does not declare. Rounded half to even, to whole units, they read 16, -2,
    -2 and 10: added back, 10 + 2 + 2 = 14, short of 16 by 2, which is the 4 x 0.5 the
    four figures' rounding allows. Refusing at the bound would refuse this document."""
    true = {"fossilGhgEmissions": Decimal("15.5"), "landManagementBiogenicCO2Removals":
            Decimal("-2.5"), "technologicalCO2Removals": Decimal("-2.5")}
    true["pcfExcludingBiogenicUptake"] = (true["fossilGhgEmissions"]
                                          + true["landManagementBiogenicCO2Removals"]
                                          + true["technologicalCO2Removals"])
    published = {k: str(v.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
                 for k, v in true.items()}
    assert published == {"fossilGhgEmissions": "16", "landManagementBiogenicCO2Removals": "-2",
                         "technologicalCO2Removals": "-2", "pcfExcludingBiogenicUptake": "10"}
    out = factor_figures(_pcf(**published))
    assert out["problems"] == [] and out["value"] == pytest.approx(14.0), out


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
