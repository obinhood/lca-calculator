"""In /reports/summary.txt the printed lines add up to the printed total, or say why not.

Each figure is rounded to 2 dp on its own. With Scope 1/2/3 at 10.00408, 10.0045 and
10.00405 kg the total, 30.01263 kg, printed as 30.01 over three lines of 10.00 each:
parts that sum to 30.00. Re-rounding a part to force the sum would print it as a figure
it is not, so each line keeps its own rounding and the block carries one line saying
what the printed lines sum to and that the total is the unrounded sum.

Factors of 1 kg per unit are loaded so each line's emissions equal its quantity:
  lpg 10.00408 L (Scope 1), steam 10.0045 kWh (Scope 2), train 10.00405 pkm (Scope 3).
"""
from decimal import Decimal

import pytest

from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)

_FACTORS = """category,subcategory,unit,value,geography,year,gwp_set
lpg,,L,1,GB,2024,AR6
steam,,kWh,1,GB,2024,AR6
train,,pkm,1,GB,2024,AR6
"""


def _run(api, name, quantities):  # noqa: F811
    api.load_factors(_FACTORS)
    org = api.org(name)
    org.upload([("2025-03-15", c, "", f"{c} line", q, u, "GB")
                for (c, u), q in zip((("lpg", "L"), ("steam", "kWh"), ("train", "pkm")),
                                     quantities)])
    run = org.run()
    s = org.ok(org.get("/results/summary", run_id=run))
    assert s["total_co2e"] == pytest.approx(sum(quantities), abs=1e-12)
    return org, run


def _txt(org, run):
    r = org.get("/reports/summary.txt", run_id=run)
    assert r.status_code == 200
    return r.text


def _text(api, name, quantities):  # noqa: F811
    return _txt(*_run(api, name, quantities))


def _block(text, title):
    """The indented lines under a block title, up to the next blank line."""
    lines = text.split("\n")
    i = lines.index(title)
    out = []
    for ln in lines[i + 1:]:
        if not ln.startswith("  "):
            break
        out.append(ln)
    return out


def _printed(ln):
    return Decimal(ln.rsplit(": ", 1)[1].split(" ")[0])


@pytest.mark.parametrize("title", ["By scope:", "By category:"])
def test_lines_that_do_not_add_up_say_so(api, title):  # noqa: F811
    text = _text(api, "Rounding", (10.00408, 10.0045, 10.00405))
    assert text.startswith("Total (location-based): 30.01 kgCO2e")
    block = _block(text, title)
    parts = [ln for ln in block if ln.endswith(" kgCO2e") and not ln.startswith("  Rounding")]
    # Each line keeps its own correct rounding: none is bent to force the sum.
    assert [_printed(ln) for ln in parts] == [Decimal("10.00")] * 3, block
    note = [ln for ln in block if ln.startswith("  Rounding:")]
    assert note == ["  Rounding: each line is rounded to 2 dp on its own, so these lines "
                    "sum to 30.00 kgCO2e; unrounded they sum to the total, 30.01 kgCO2e."], block


def test_lines_that_add_up_carry_no_note(api):  # noqa: F811
    # The cause varied: these remainders (0.001 + 0 + 0.002) add up to under half a
    # hundredth, so the total of 30.003 prints as 30.00, which the three 10.00 lines sum to.
    text = _text(api, "Clean", (10.001, 10.0, 10.002))
    assert text.startswith("Total (location-based): 30.00 kgCO2e")
    assert "Rounding:" not in text


def test_lines_that_do_not_add_up_unrounded_are_not_blamed_on_rounding(api):  # noqa: F811
    # A frozen total that has diverged from its lines cannot happen through the API; it
    # is written here directly, the only way to reach the case the guard exists for.
    org, run = _run(api, "Diverged", (10.00408, 10.0045, 10.00405))
    assert "  Rounding:" in _txt(org, run)
    from app.models import CalculationRun
    with api.Session() as db:
        db.get(CalculationRun, run).total_co2e = 40.0
        db.commit()
    text = _txt(org, run)
    assert text.startswith("Total (location-based): 40.00 kgCO2e")
    assert "Rounding:" not in text
    want = ("  These lines sum to 30.01 kgCO2e, which is NOT the total of 40.00 kgCO2e: "
            "the total no longer matches the lines behind it.")
    assert text.split("\n").count(want) == 2, text
