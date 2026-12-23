"""What the hourly report says about its own rules is exactly what they do.

Found by the adversarial review of claude/hourly-matching-states-its-rules (ba0131c),
each reproduced there through GET /reports/hourly_scope2:
  - README, the SPA note and the report catalogue said registration order "never moves
    a figure". Two spread certificates at one rate, registered in opposite orders, put
    2,400 kWh against a different certificate in certificates.apportioned.listed. The
    scores and totals were identical; the per-certificate attribution was not.
  - A total nulled because it overflowed a double sat beside a withheld_reason of None,
    and beside coverage and pricing reasons of None. Only the top-level
    figures_not_finite said why it was null.
  - The overflow's remedy named DELETE /hourly/loads/{id}, but the report gave no id and,
    by default, no hour row to find one from. Uploading the meter-hour again replaces it.

Fixtures and helpers are the ones tests/test_hourly_states_its_rules.py defines: the
real app on the database `alembic upgrade head` builds, with rows planted as stored.
"""
import io
import pathlib
import re

import pytest

from tests.test_hourly_states_its_rules import (  # noqa: F401  (api, migrated: fixtures)
    DAY, NONE_NOT_FINITE, Org, _apportioned, _ok, _rates, api, migrated,
)


def _blocks_marked(node, path=""):
    """{path: its `not_finite` list} for every block of the payload that carries one."""
    found = {}
    if isinstance(node, dict):
        if "not_finite" in node:
            found[path] = node["not_finite"]
        for k, v in node.items():
            found.update(_blocks_marked(v, f"{path}.{k}" if path else k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found.update(_blocks_marked(v, f"{path}[{i}]"))
    return found


# --- registration order moves no score or total, and the report says what it does move --

def test_equal_intensity_attribution_follows_the_id_and_every_claim_says_so(api):
    """The review's r_tie. Load 100 kWh in every hour of the day, residual 0.3. DAY:
    2,400 kWh over the day, 100 an hour. WEEK: 16,800 kWh over the 168 hours from the
    day's start, 100 an hour. Both at 0 kg/kWh, both spread. Each hour holds 200 kWh for
    a load of 100, so it is fully matched (CFE 100%, 0 kg), all from spread certificates
    (2,400 kWh). Their energy in the day is 2,400 + 24 x 100 = 4,800 kWh. Without them
    nothing is matched: 2,400 x 0.3 = 720 kg. At equal intensity and both spread, the
    lowest id is drawn first, so the certificate registered first takes all 2,400 kWh.
    The scores and totals are the same in either order; which certificate the match is
    attributed to is not, so a claim that registration order moves no figure is false."""
    _rates(api, residual=0.3)
    seen = {}
    for name, kinds in (("DayFirst", ("DAY", "WEEK")), ("WeekFirst", ("WEEK", "DAY"))):
        org = Org(api, name)
        p = org.period()
        org.load(100.0)
        for kind in kinds:
            if kind == "DAY":
                org.cert(f"DAY-{name}", DAY[0], DAY[24], 2400.0)
            else:
                org.cert(f"WEEK-{name}", DAY[0], "2027-01-08T00:00:00", 16800.0)
        body = _ok(org.report(p))
        a = _apportioned(body)
        seen[name] = {
            "scores": (body["cfe"]["cfe_score_pct"], body["cfe"]["matched_kwh"],
                       body["emissions"]["hourly_market_based_kg_co2e"],
                       a["kwh_in_period"], a["matched_kwh"],
                       a["without_apportioned_matching"]["hourly_market_based_kg_co2e"]),
            "listed": {x["certificate"].split("-")[0].split("/")[1]: x["matched_kwh"]
                       for x in a["listed"]},
        }
        allocation_note = body["cfe"]["allocation"]["note"]
        listed_note = a["note"]
    assert seen["DayFirst"]["scores"] == seen["WeekFirst"]["scores"] == (
        100.0, 2400.0, 0.0, 4800.0, 2400.0, 720.0)
    # The first registered (the lower id) is drawn first: the attribution follows it.
    assert seen["DayFirst"]["listed"] == {"DAY": 2400.0, "WEEK": 0.0}
    assert seen["WeekFirst"]["listed"] == {"DAY": 0.0, "WEEK": 2400.0}

    # So every place that states the rule claims the scores and totals, not every figure,
    # and the payload says what the id decides.
    from app.reports.framework_guidance import FRAMEWORKS
    readme = " ".join(pathlib.Path("README.md").read_text().split())
    ts = pathlib.Path("frontend/src/frameworks.ts").read_text()
    spa = ts[ts.index('key: "hourly_scope2"'):]
    spa = spa[:spa.index("params:")]
    said = " ".join(FRAMEWORKS["ghg_protocol_scope2"]["key_points"])
    for where, text in (("README", readme), ("SPA", spa), ("catalogue", said)):
        assert "registration order never moves a figure" not in text, where
        assert ("so registration order never moves a score or total; between "
                "certificates of equal intensity, which one a match is attributed to "
                "follows the lowest certificate id") in text, where
    assert "publish the same figures" not in allocation_note
    assert "publish the same scores and totals" in allocation_note
    assert ("each one's matched_kwh in certificates.apportioned.listed, follows the "
            "certificate id") in allocation_note
    assert "the lower certificate id is drawn first" in listed_note

