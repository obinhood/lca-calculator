"""Electricity counts in an energy figure when its run priced it as electricity, whatever
the line is called, and the renewable share divides certificates by the same lines.

The engine reads the carrier from the activity's name or the bound factor's
(services/energy_carrier.py), so certificates reach 'uk electricity', 'grid' and 'power'. The
energy figures compared the category with the literal 'electricity'. Measured on 4588278c with
1,000 kWh recorded as 'electricity', 9,000 kWh as 'uk electricity' and an 8,000 kWh REC:

    ESRS E1-5        1 MWh, complete false, renewable share 800%
    SECR, ESOS, GRI  1,000 kWh, 'uk electricity' named as omitted, ESOS never ready

Derived by hand: 1,000 + 9,000 = 10,000 kWh = 10 MWh, and 8,000 / 10,000 = 80%.
"""
import json

import pytest

from app.models import EmissionFactor, EmissionLineItem
from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)

_HEAD = "category,subcategory,unit,value,geography,year,gwp_set\n"


def _aid(api, org, description):
    from app.models import ActivityRecord
    with api.Session() as db:
        return db.query(ActivityRecord.id).filter(
            ActivityRecord.organisation_id == org.id,
            ActivityRecord.description == description).scalar()


def _factor(api, category, value=0.2, unit="kWh"):
    """The id of a GB 2025 factor of this category, loaded if the test has not yet."""
    with api.Session() as db:
        n = db.query(EmissionFactor).count()
        q = db.query(EmissionFactor.id).filter(
            EmissionFactor.category == category, EmissionFactor.unit == unit,
            EmissionFactor.source == "TEST_LOADER")
        if q.scalar() is None:
            api.load_factors(f"{_HEAD}{category},,{unit},{value},GB,2025,AR6\n",
                             version=f"2025.{n}")
        return q.scalar()


def _rec(org, kwh, year=2025):
    org.ok(org.post("/market_instruments", instrument_type="rec", kg_co2e_per_kwh=0.0,
                    coverage_kwh=kwh, market="GB", start_date=f"{year}-01-01",
                    end_date=f"{year}-12-31"))


def _site(api, name, lines, rec=8000, scope="2"):
    """An org with `lines` (category, kWh, factor category or None for the literal match,
    unit), the second and later declared `scope`, and one REC."""
    org = api.org(name)
    org.consolidate()
    for _cat, _q, priced_by, unit in lines:
        if priced_by:
            _factor(api, priced_by, unit=unit)
    org.upload([(f"2025-{i + 1:02d}-15", cat, "", f"line {i}", q, unit, "GB")
                for i, (cat, q, _p, unit) in enumerate(lines)])
    for i, (_cat, _q, priced_by, unit) in enumerate(lines):
        if priced_by:
            aid = _aid(api, org, f"line {i}")
            org.ok(org.post("/activities/scope", scope=scope, activity_ids=str(aid)))
            org.ok(org.post(f"/mappings/{aid}/override",
                            factor_id=_factor(api, priced_by, unit=unit)))
    if rec:
        _rec(org, rec)
    period = org.period()
    org.screen(period)
    return org, period


def _e1(org, run):
    return org.report("esrs_e1", run_id=run)["e1_5_energy_consumption"]


def _energies(org, run):
    """Every energy figure the five frameworks publish over one run, in kWh, with the
    completeness each states."""
    secr = org.report("secr", run_id=run)["energy_use_kwh"]
    gri = org.report("gri", run_id=run)["gri_302_1_energy"]
    eco = org.report("ecovadis", run_id=run)["kpis"]
    e1, esos = _e1(org, run), org.report("esos", run_id=run)
    return {"secr": (secr["electricity"], secr["complete"]),
            "gri": (gri["by_carrier_mwh"]["electricity"] * 1000, gri["complete"]),
            "ecovadis": (eco["energy_kwh"], eco["energy_complete"]),
            "esrs": (e1["by_carrier_mwh"]["electricity"] * 1000, e1["complete"]),
            "esos": (esos["by_carrier_kwh"]["electricity"], esos["report_ready"])}


# name in the test -> (the category uploaded, the factor that prices it)
_NAMES = {"literal": ("electricity", "electricity"),
          "desnz": ("uk electricity", "uk electricity"),
          "purchased": ("purchased_electricity", "purchased_electricity"),
          "grid": ("grid", "grid"), "power": ("power", "power"),
          # The category says nothing, or another carrier: the factor prices electricity.
          "by factor": ("site 4", "grid"), "gas by name": ("gas", "grid"),
          "diesel by name": ("diesel", "grid")}


@pytest.mark.parametrize("name", list(_NAMES))
def test_electricity_counts_under_any_name_in_every_energy_figure(api, name):  # noqa: F811
    category, factor = _NAMES[name]
    org, period = _site(api, f"Any {name}", [("electricity", 1000, None, "kWh"),
                                             (category, 9000, factor, "kWh")])
    run = org.run(period)
    for report, (kwh, complete) in _energies(org, run).items():
        assert kwh == pytest.approx(10000.0), (report, kwh)
        assert complete is True, report
    e = _e1(org, run)
    assert e["total_mwh"] == pytest.approx(10.0)
    assert e["electricity_renewable_contractual_mwh"] == pytest.approx(8.0)
    assert e["electricity_renewable_share_pct"] == pytest.approx(80.0)      # was 800.0
    assert "electricity_renewable_share_reason" not in e


def test_scope3_electricity_is_not_the_organisations_consumption(api):  # noqa: F811
    """T&D losses and well-to-tank electricity carry the word and are Scope 3. They stay
    out of the total, named as omitted by the figure that reads every scope, and the share
    is the certificates over the 1,000 kWh consumed: the REC covers all of it, 100%."""
    org, period = _site(api, "Losses", [("electricity", 1000, None, "kWh"),
                                        ("electricity_td", 9000, "electricity_td", "kWh")],
                        scope="3")
    run = org.run(period)
    e = _e1(org, run)
    assert e["total_mwh"] == pytest.approx(1.0)
    assert (e["complete"], e["carriers_omitted"]) == (True, None)
    assert e["electricity_renewable_share_pct"] == pytest.approx(100.0)
    secr = org.report("secr", run_id=run)["energy_use_kwh"]
    assert secr["total_kwh"] == pytest.approx(1000.0)
    assert (secr["complete"], secr["carriers_omitted"]) == (False, {"electricity_td": 1})
    # A Scope 3 line is left out for what it is, not for what an older run did not record.
    assert not any("Recompute" in n for n in secr["notes"]), secr["notes"]


def test_heat_and_gas_stay_what_they_are(api):  # noqa: F811
    """Control: Scope 2 heat is known not to be electricity, so it does not withhold the
    share. 1,000 kWh of electricity, all covered: 100%."""
    org, period = _site(api, "Heat", [("electricity", 1000, None, "kWh"),
                                      ("heat", 9000, "heat", "kWh"),
                                      ("gas", 500, "gas", "kWh")])
    e = _e1(org, org.run(period))
    assert e["by_carrier_mwh"] == pytest.approx({"electricity": 1.0, "gas": 0.5, "diesel": 0})
    assert e["carriers_omitted"] == {"heat": 1}
    assert e["electricity_renewable_share_pct"] == pytest.approx(100.0)


# --- What a run froze decides, never the live row -----------------------------------------

def _as_frozen(api, run, description_like, change):
    """Rewrite the frozen market detail of one line of `run`, as an earlier engine froze it."""
    from app.models import ActivityRecord
    with api.Session() as db:
        for li in db.query(EmissionLineItem).join(
                ActivityRecord, ActivityRecord.id == EmissionLineItem.activity_id).filter(
                EmissionLineItem.run_id == run, EmissionLineItem.method == "market",
                ActivityRecord.description == description_like):
            d = json.loads(li.details)
            change(d)
            li.details = json.dumps(d)
        db.commit()


def _before_23_december(d):
    """The market line the engine wrote while it knew the category 'electricity' alone."""
    for k in [k for k in d if k.startswith(("kwh", "residual_mix", "instruments_skipped"))]:
        del d[k]
    d.pop("allocations", None)
    d.pop("scope2_carrier", None)
    d["method_basis"] = "grid_average_fallback"
    d["fallback_reason"] = "non-electricity scope 2: electricity instruments not applicable"


def _rename_live(api, org, category):
    from app.models import ActivityRecord
    with api.Session() as db:
        a = db.get(ActivityRecord, _aid(api, org, "line 1"))
        a.category, a.factor_id = category, None
        db.commit()


def test_a_run_frozen_since_the_carrier_rule_is_read_from_its_allocations(api):  # noqa: F811
    """A run of 23 to 28 December 2026 froze no carrier, but it wrote allocations on every
    line it priced as electricity. Its figure moves from 800% to 80%, and a later edit of
    the live activity does not move it back."""
    org, period = _site(api, "Filed", [("electricity", 1000, None, "kWh"),
                                       ("uk electricity", 9000, "uk electricity", "kWh")])
    run = org.run(period)
    for line in ("line 0", "line 1"):
        _as_frozen(api, run, line, lambda d: d.pop("scope2_carrier", None))
    _rename_live(api, org, "stationery")
    e = _e1(org, run)
    assert (e["total_mwh"], e["complete"]) == (pytest.approx(10.0), True)
    assert e["electricity_renewable_share_pct"] == pytest.approx(80.0)


def test_an_older_run_that_did_not_record_the_carrier_states_no_share(api):  # noqa: F811
    """The old engine priced 'uk electricity' as something else and froze that. The figure
    stays the 1,000 kWh it was filed with, omitted and incomplete, and the share is null:
    the REC covers all of the 1,000 kWh, and 100% is not the share of the 10,000 consumed.
    The remedy printed is a recompute, which gives 80%."""
    org, period = _site(api, "Old", [("electricity", 1000, None, "kWh"),
                                     ("uk electricity", 9000, "uk electricity", "kWh")],
                        rec=1000)
    run = org.run(period)
    _as_frozen(api, run, "line 1", _before_23_december)
    _rename_live(api, org, "electricity")       # the live row is never the evidence
    e = _e1(org, run)
    assert (e["total_mwh"], e["complete"]) == (pytest.approx(1.0), False)
    assert e["carriers_omitted"] == {"uk electricity": 1}
    assert e["electricity_renewable_contractual_mwh"] == pytest.approx(1.0)
    assert e["electricity_renewable_share_pct"] is None
    why = e["electricity_renewable_share_reason"]
    assert "does not record whether uk electricity (1 line) is electricity" in why
    assert "POST /calculate/run" in why
    esos = org.report("esos", run_id=run)
    assert esos["report_ready"] is False
    told = [b for b in esos["blockers"] if "uk electricity" in b]
    assert len(told) == 1 and "POST /calculate/run" in told[0], esos["blockers"]
    assert "outside this platform" not in told[0], told[0]
    # The remedy, taken, on the row as it was recorded.
    _rename_live(api, org, "uk electricity")
    aid = _aid(api, org, "line 1")
    org.ok(org.post(f"/mappings/{aid}/override", factor_id=_factor(api, "uk electricity")))
    e = _e1(org, org.run(period))
    assert e["total_mwh"] == pytest.approx(10.0)
    assert e["electricity_renewable_share_pct"] == pytest.approx(10.0)      # 1,000 / 10,000


def test_an_older_total_is_not_differenced_with_one_that_counts_more(api):  # noqa: F811
    """10,000 kWh each year, 9,000 of it 'uk electricity' and the 2024 run frozen before the
    carrier rule: 1,000 against 10,000 is the counting rule's 900%, not the year's change."""
    org = api.org("TwoYears")
    org.consolidate()
    _factor(api, "uk electricity")
    runs = {}
    for y in (2024, 2025):
        org.upload([(f"{y}-02-15", "electricity", "", f"e {y}", 1000, "kWh", "GB"),
                    (f"{y}-03-15", "uk electricity", "", f"uk {y}", 9000, "kWh", "GB")],
                   name=f"{y}.csv")
        aid = _aid(api, org, f"uk {y}")
        org.ok(org.post(f"/mappings/{aid}/override", factor_id=_factor(api, "uk electricity")))
        runs[y] = (org.period(f"FY{y}", f"{y}-01-01", f"{y}-12-31"),)
    ids = {y: org.run(p) for y, (p,) in runs.items()}

    def energy():
        block = org.report("secr", run_id=ids[2025], comparative_run_id=ids[2024])[
            "prior_year_comparative"]
        assert block["status"] == "computed", block["reason"]
        return block["figures"]["energy_use_kwh"]
    got = energy()                      # CONTROL: both runs record the carrier
    assert (got["current"], got["prior"], got["change"]) == pytest.approx((10000, 10000, 0))
    _as_frozen(api, ids[2024], "uk 2024", _before_23_december)
    got = energy()
    assert (got["current"], got["prior"], got["change"]) == (pytest.approx(10000), None, None)


def test_a_share_over_the_whole_is_withheld(api):  # noqa: F811
    """A run frozen before the quantity was reads the live one, which can be edited: 1,000
    kWh covered of a line that now says 500 is 200%. No share is stated."""
    from app.models import ActivityRecord
    org, period = _site(api, "Shrunk", [("electricity", 1000, None, "kWh")], rec=1000)
    run = org.run(period)
    with api.Session() as db:
        li = db.query(EmissionLineItem).filter(EmissionLineItem.run_id == run,
                                               EmissionLineItem.method == "location").one()
        d = json.loads(li.details)
        del d["quantity"]
        li.details = json.dumps(d)
        db.query(ActivityRecord).filter(ActivityRecord.organisation_id == org.id).update(
            {"quantity": 500.0})
        db.commit()
    e = _e1(org, run)
    assert e["electricity_renewable_share_pct"] is None
    assert "1000.000 kWh of an electricity total of 500.000 kWh" in \
        e["electricity_renewable_share_reason"]


# --- Electricity the total cannot hold withholds the share, with a remedy that works ------

def test_electricity_in_no_energy_unit_withholds_the_share(api):  # noqa: F811
    """500 GBP of electricity is electricity, and no kWh. The certificates cover all of the
    1,000 kWh beside it, and 100% would leave the bought half out."""
    org, period = _site(api, "Spend", [("electricity", 1000, None, "kWh"),
                                       ("power", 500, "power", "GBP")])
    e = _e1(org, org.run(period))
    assert (e["total_mwh"], e["complete"]) == (pytest.approx(1.0), False)
    assert e["carriers_omitted"] == {"power": 1}
    assert e["electricity_renewable_share_pct"] is None
    assert "power (1 line) is electricity recorded in a unit" in \
        e["electricity_renewable_share_reason"]


def test_a_scope2_line_nothing_identifies_withholds_the_share_until_it_is_bound(api):  # noqa: F811
    org, period = _site(api, "Unnamed", [("electricity", 1000, None, "kWh"),
                                         ("site 4", 9000, "site 4", "kWh")])
    e = _e1(org, org.run(period))
    assert e["electricity_renewable_share_pct"] is None
    aid = _aid(api, org, "line 1")
    why = e["electricity_renewable_share_reason"]
    assert "nothing identifies the energy site 4 (1 line) carries" in why
    assert f"ind each of activities {aid} to a factor that names its carrier" in why
    assert "POST /mappings/{activity_id}/override?factor_id=" in why
    org.ok(org.post(f"/mappings/{aid}/override", factor_id=_factor(api, "grid")))
    assert _e1(org, org.run(period))["electricity_renewable_share_pct"] == pytest.approx(80.0)


def test_electricity_declared_scope1_withholds_the_share_until_declared_bought(api):  # noqa: F811
    org, period = _site(api, "Scope1", [("electricity", 1000, None, "kWh"),
                                        ("uk electricity", 9000, "uk electricity", "kWh")],
                        scope="1")
    e = _e1(org, org.run(period))
    assert (e["total_mwh"], e["carriers_omitted"]) == (pytest.approx(1.0), {"uk electricity": 1})
    assert e["electricity_renewable_share_pct"] is None
    aid = _aid(api, org, "line 1")
    route = f"/activities/scope?scope=2&activity_ids={aid}"
    assert f"POST {route}" in e["electricity_renewable_share_reason"]
    org.ok(org.c.post(route, headers=org.h))
    assert _e1(org, org.run(period))["electricity_renewable_share_pct"] == pytest.approx(80.0)


def test_the_share_weights_certificates_as_the_total_weights_the_line(api):  # noqa: F811
    """1,000 kWh of the organisation's own and 1,000 kWh of 'power' at a 40% joint venture,
    with a 1,500 kWh REC. The total is 1,000 + 0.4 x 1,000 = 1,400 kWh. The REC covers the
    first line whole and 500 kWh of the second: 1,000 + 0.4 x 500 = 1,200 kWh consolidated,
    1,500 gross. 1,200 / 1,400 = 85.71%."""
    from tests.report_gates_util import EQUITY
    org, period = _site(api, "JV", [("electricity", 1000, None, "kWh"),
                                    ("power", 1000, "power", "kWh")], rec=1500)
    org.consolidate("equity_share", EQUITY)
    jv = org.ok(org.post("/entities", name="JV", equity_share_pct=40.0,
                         accounting_category="joint_venture_incorporated"))["id"]
    org.ok(org.post("/activities/entity", entity_id=jv, category="power"))
    e = _e1(org, org.run(period))
    assert e["total_mwh"] == pytest.approx(1.4)
    assert e["electricity_renewable_contractual_gross_mwh"] == pytest.approx(1.5)
    assert e["electricity_renewable_contractual_mwh"] == pytest.approx(1.2)
    assert e["electricity_renewable_share_pct"] == pytest.approx(85.71)
