"""The resolver binds the factor the activity's own year, spelling and currency call for.

Three ways an upload bound the wrong factor, or none, through POST /activities/upload_csv:

* CC-04. The activity's year was never passed to the resolver, so with two live vintages
  of one factor every row bound the newest, whatever year it was consumed in, and the
  mapping said `exact`. The vintage matching the activity's year (or its consumption
  window's) is preferred now; when that vintage is not live the newest still binds, as
  documented, but the mapping says `year_fallback`.
* CC-08. The upload lowercases a category; the DESNZ loader keeps 'Fuels' and
  'UK electricity'; the match was case-sensitive. A real DESNZ row never mapped.
* CC-09. A spend factor's unit is its currency, and the unit test refused every pair of
  differing currencies, although the engine prices them through CPI and base-year FX.

Each case is paired with a control that differs in the cause alone.
"""
import json

import pytest

from app.models import EmissionFactor, EmissionLineItem, FxRate, PriceIndex
from tests.resolver_util import WINDOWED, live, migrated  # noqa: F401  (fixtures)


# --- CC-04: the activity's year picks the vintage ------------------------------------------

def test_the_activity_year_picks_the_factor_vintage_and_a_fallback_says_so(live):
    hdr, _ = live.org("Vintages")
    h22, h23, h24 = (live.factor("heat", v, year=y, source="DESNZ_H")
                     for y, v in ((2022, 0.21), (2023, 0.19), (2024, 0.17)))
    # 2024 superseded the 2022 vintage: a superseded row stays unreachable even for the
    # year it was published for (CC-04 part B, documented: "the resolver then uses the
    # newest"). Only its basis says what happened.
    with live.Session() as db:
        db.get(EmissionFactor, h24).supersedes_id = h22
        db.commit()
    body = live.upload(hdr,
                       "2022-06-01,heat,,FY2022 heat,1000,kWh,GB,,",
                       "2023-06-01,heat,,FY2023 heat,1000,kWh,GB,,",
                       "2024-06-01,heat,,FY2024 heat,1000,kWh,GB,,",
                       "2025-06-01,heat,,FY2025 heat,1000,kWh,GB,,",
                       # A bill dated in January for December's heat: its window's year.
                       "2024-01-10,heat,,December 2023 bill,1000,kWh,GB,2023-12-01,2023-12-31",
                       header=WINDOWED)
    assert body["mapping"] == {"auto": 5, "needs_review": 0, "unmapped": 0}, body
    got = {d: (live.row(d)["factor_id"], live.row(d)["basis"], live.row(d)["status"])
           for d in ("FY2022 heat", "FY2023 heat", "FY2024 heat", "FY2025 heat",
                     "December 2023 bill")}
    assert got == {
        "FY2023 heat": (h23, "exact", "auto"),
        "FY2024 heat": (h24, "exact", "auto"),
        "December 2023 bill": (h23, "exact", "auto"),
        # No live vintage for the year: the newest binds, and the mapping says so.
        "FY2025 heat": (h24, "year_fallback", "auto"),
        "FY2022 heat": (h24, "year_fallback", "auto"),
    }, got
    run = live.run(hdr)
    # 1000 kWh each: 0.19 (FY2023, December 2023) and 0.17 (FY2022, FY2024, FY2025).
    assert run["total_co2e"] == pytest.approx(2 * 1000 * 0.19 + 3 * 1000 * 0.17)
    # The new basis is scored: an exact identity in another vintage is technologically
    # exact; the year gap is the TEMPORAL indicator's to score (FY2022 vs 2024: 2 years).
    with live.Session() as db:
        fallback = [li for li in db.query(EmissionLineItem).filter(
            EmissionLineItem.run_id == run["run"]["id"], EmissionLineItem.method == "location")
            if li.activity_id == live.row("FY2022 heat")["id"]]
        (line,) = fallback
        ind = json.loads(line.details)["data_quality"]["indicators"]
    assert (ind["technological"], ind["temporal"]) == (1, 2), ind


def test_an_activity_with_no_usable_year_is_not_called_a_year_fallback(live):
    """Unknown is not a no: with no date the resolver cannot say the year differs, so the
    newest binds as before and the basis claims nothing about the year."""
    hdr, _ = live.org("Undated")
    live.factor("heat", 0.19, year=2023)
    h24 = live.factor("heat", 0.17, year=2024)
    live.upload(hdr, "not-a-date,heat,,undated heat,1000,kWh,GB,,", header=WINDOWED)
    assert (live.row("undated heat")["factor_id"], live.row("undated heat")["basis"]) == (
        h24, "exact")


def test_an_undated_activity_binds_the_newest_vintage_not_a_factor_with_no_year(live):
    """With no activity year there is no vintage to prefer. The preference was still
    applied, as `year IS NULL`, so a factor with no year outranked every dated one."""
    hdr, _ = live.org("No year either")
    live.factor("cooling", 0.50, year=None)
    newest = live.factor("cooling", 0.10, year=2024)
    live.upload(hdr, "not-a-date,cooling,,undated cooling,1000,kWh,GB,,",
                # CONTROL, the cause varied: the same line, dated, binds the same vintage.
                "2024-06-01,cooling,,dated cooling,1000,kWh,GB,,", header=WINDOWED)
    for d in ("undated cooling", "dated cooling"):
        assert (live.row(d)["factor_id"], live.row(d)["basis"]) == (newest, "exact"), d


# --- CC-08: a DESNZ category binds however it is cased ----------------------------------------

def test_a_desnz_category_maps_however_the_upload_cases_it(live):
    hdr, _ = live.org("Desnz")
    ids = live.desnz()
    gas = ids[("Fuels", "Gaseous fuels / Natural gas")]
    power = ids[("UK electricity", "Electricity generated")]
    steel = live.factor("steel", 2.0, year=2024, unit="kg")     # CONTROL: stored lower case
    body = live.upload(hdr,
                       "2024-06-01,Fuels,Gaseous fuels / Natural gas,gas bill,10000,kWh,GB",
                       "2024-06-01,UK electricity,Electricity generated,power bill,10000,kWh,GB",
                       "2024-06-01,Steel,,coil,5,kg,GB")
    # The natural gas row carries DESNZ's per-gas lines, so it is vintage-free and binds.
    # UK electricity is published as an AR5 total only: under the AR6 default it is
    # SUGGESTED for review (the vintage fallback), exactly as a lower-case row would be.
    assert body["mapping"] == {"auto": 2, "needs_review": 1, "unmapped": 0}, body
    assert (live.row("gas bill")["factor_id"], live.row("gas bill")["basis"]) == (gas, "exact")
    assert (live.row("power bill")["suggested"], live.row("power bill")["basis"]) == (
        power, "exact+vintage_fallback")
    assert live.row("coil")["factor_id"] == steel


# --- CC-09: spend in another currency binds its spend factor ----------------------------------

def test_spend_in_another_currency_binds_and_is_priced_through_cpi_and_fx(live):
    hdr, _ = live.org("Spend")
    # Published for 2025, priced in 2021 pounds: the vintage matches the spend's year,
    # the base year is what the engine deflates to.
    spend = live.factor("spend", 0.045, subcategory="professional_services", unit="GBP",
                        year=2025, method="spend_based", base_year=2021)
    avg = live.factor("stationery", 0.3, unit="GBP", year=2025)  # CONTROL: not spend-based
    live.add(PriceIndex(currency="EUR", year=2021, index_value=100.0),
             PriceIndex(currency="EUR", year=2025, index_value=119.0),
             FxRate(base_currency="EUR", quote_currency="GBP", year=2021, rate=0.86))
    body = live.upload(hdr,
                       "2025-03-01,spend,professional_services,EUR invoice,10000,EUR,GB",
                       "2025-03-01,spend,professional_services,USD invoice,10000,USD,GB",
                       "2025-03-01,stationery,,EUR paper,100,EUR,GB")
    assert (live.row("EUR invoice")["factor_id"], live.row("EUR invoice")["basis"]) == (
        spend, "exact")
    assert live.row("USD invoice")["factor_id"] == spend
    # A currency is converted only on the spend path, through CPI and base-year FX. An
    # average-data factor quoted per GBP is identity-or-reject, as before.
    assert live.row("EUR paper")["factor_id"] is None and avg != spend
    assert body["mapping"]["auto"] == 2, body
    run = live.run(hdr)
    # 10,000 EUR deflated 2025 -> 2021 (100/119), converted at the 2021 rate (0.86 GBP per
    # EUR), at 0.045 kg per GBP.
    assert run["total_co2e"] == pytest.approx(10000 * 100 / 119 * 0.86 * 0.045)
    # USD has no price index: bound, and excluded by the engine with its reason.
    reasons = [e["error"] for e in run["exclusions"]]
    assert any("price index for USD" in r for r in reasons), reasons
