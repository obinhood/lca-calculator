"""An energy figure is complete when every line that carries energy is in it, and a line
carries energy because of what it IS, never because it is weighed in kilograms.

`_energy_kwh` (SECR energy use, ESOS total consumption, ESRS E1-5, GRI 302-1, the EcoVadis
energy KPI) judged a line by its UNIT alone: anything in kg, t, L or m3 was a fuel whose
energy the total omitted. Measured on the tree this was fixed on, one FY25 run per org:

    a 3 kg refrigerant top-up, or 2,000 kg of landfilled waste, beside the same 72,000 kWh
    made the energy figure "incomplete", named the refrigerant or the waste as an omitted
    carrier, and left ESOS never ready, with a remedy ("Map these carriers or state their
    energy explicitly") that no route accepts;
    the note said the omitted line's emissions were "in the Scope 1/2 figures" for a
    Scope 3 line, because the sentence was built from the scope FILTER, not the lines;
    and the inverse: gas recorded in m3, which the build cannot convert to kWh, was left
    out of the total with complete true and ESOS ready on 40,000 kWh of 72,000.

Expected figures from the seeded demo factors and the loaded ones below:
    electricity 4 x 10,000 kWh + gas 4 x 8,000 kWh = 72,000 kWh
    waste 2,000 kg x 0.480 = 960 kg CO2e (Scope 3)
"""
import pytest

from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)

_FACTORS = """category,subcategory,unit,value,geography,year,gwp_set
refrigerant,,kg,2088,GB,2024,AR6
r410a_topup,,kg,2088,GB,2024,AR6
lpg,,L,1.56,GB,2024,AR6
flight,,L,2.52,GB,2024,AR6
gas,,m3,2.04,GB,2024,AR6
"""
_BASE_KWH = 4 * 10000 + 4 * 8000
_PERIOD = "NOT scoped to a reporting period"


def _org(api, name, extra=()):  # noqa: F811
    org = api.org(name)
    org.consolidate()
    rows = []
    for m in (1, 4, 7, 10):
        d = f"2025-{m:02d}-15"
        rows.append((d, "electricity", "", f"site electricity {d}", 10000, "kWh", "GB"))
        rows.append((d, "gas", "", f"site gas {d}", 8000, "kWh", "GB"))
    org.upload(rows + [("2025-05-20", *r) for r in extra])
    p = org.period()
    org.screen(p)
    run = org.run(p)
    return org, run, org.report("esos", run_id=run), org.report("secr", run_id=run)


def run_period(org, run):
    return org.ok(org.get("/results/summary", run_id=run))["run"]["reporting_period_id"]


def _assert_priced(org, run, n):
    """Every activity priced: the line under test is in the run's emissions."""
    s = org.ok(org.get("/results/summary", run_id=run))
    assert s["coverage"]["activities_calculated"] == n, s["coverage"]
    assert s["coverage"]["coverage_pct"] == 100.0 and not s.get("partial")


def test_a_refrigerant_leak_or_landfilled_waste_carries_no_energy(api):  # noqa: F811
    api.load_factors(_FACTORS)
    cases = {
        "CTRL": (),
        "REFR": (("refrigerant", "", "R-410A chiller top-up", 3, "kg", "GB"),),
        "WASTE": (("waste", "landfill_msw", "site skips", 2000, "kg", "GB"),),
    }
    for name, extra in cases.items():
        org, run, esos, secr = _org(api, f"Energy{name}", extra)
        _assert_priced(org, run, 8 + len(extra))
        assert esos["total_energy_kwh"] == pytest.approx(_BASE_KWH), name
        assert esos["carriers_omitted"] == [], (name, esos["carriers_omitted"])
        assert esos["report_ready"] is True, (name, esos["blockers"])
        e = secr["energy_use_kwh"]
        assert e["complete"] is True, (name, e.get("carriers_omitted"), e["notes"])
        assert "carriers_omitted" not in e, name
        if name == "WASTE":       # priced, and in Scope 3: 2,000 kg x 0.480
            assert secr["emissions_tco2e"]["scope3_voluntary"] == pytest.approx(0.96)


def test_the_omission_note_names_the_scopes_the_omitted_lines_are_in(api):  # noqa: F811
    api.load_factors(_FACTORS)
    lpg = ("lpg", "", "forklift LPG", 500, "L", "GB")              # Scope 1
    flight = ("flight", "", "charter fuel", 400, "L", "GB")        # Scope 3
    for name, extra, where in (("Lpg", (lpg,), "Scope 1"), ("Flight", (flight,), "Scope 3"),
                               ("Both", (lpg, flight), "Scope 1/3")):
        org, run, esos, secr = _org(api, f"Omit{name}", extra)
        e = secr["energy_use_kwh"]
        assert e["complete"] is False, name
        assert e["total_kwh"] == pytest.approx(_BASE_KWH), name
        note = [n for n in e["notes"] if "NOT in this kWh total" in n]
        assert len(note) == 1, e["notes"]
        assert f"their emissions ARE in the {where} figures" in note[0], note[0]
        assert "Scope 1/2" not in note[0], note[0]
        # ESOS refuses the total, says why in terms of what this build converts, and
        # prints no remedy that no route accepts. It publishes no emissions, so it does
        # not point at emissions "beside" its figure.
        assert esos["report_ready"] is False
        b = [x for x in esos["blockers"] if "converts only electricity, gas and diesel" in x]
        assert len(b) == 1, esos["blockers"]
        assert "state their energy" not in b[0] and "Map these carriers" not in b[0], b[0]
        assert "beside it" not in b[0], b[0]


def test_an_unclassified_category_in_a_mass_unit_is_neither_omitted_nor_complete(api):  # noqa: F811
    """`r410a_topup` is not a category this build knows. 12 kg of it could be refrigerant
    or a solid fuel: calling it an omitted energy carrier asserts a fuel nobody recorded,
    and calling the total complete asserts it is not one. Neither is known."""
    api.load_factors(_FACTORS)
    org, run, esos, secr = _org(
        api, "Unclassified", (("r410a_topup", "", "chiller", 12, "kg", "GB"),))
    _assert_priced(org, run, 9)
    e = secr["energy_use_kwh"]
    assert e["total_kwh"] == pytest.approx(_BASE_KWH)
    assert "r410a_topup" not in (e.get("carriers_omitted") or {}), e
    assert e.get("carriers_unclassified") == {"r410a_topup": 1}, e
    assert e["complete"] is None
    assert e["determinable"] is True        # the kWh figure itself is measured
    # The worked sum still reconciles, so it must not read as a complete total.
    shown = next(f for f in secr["derivations"]["figures"] if f["figure"] == "Energy use")
    assert shown["reconciles"] is True
    assert "COMPLETENESS UNDETERMINED: r410a_topup" in shown["note"], shown["note"]
    assert esos["carriers_omitted"] == []
    assert esos.get("carriers_unclassified") == ["r410a_topup"], esos
    assert esos["report_ready"] is False
    b = [x for x in esos["blockers"] if "r410a_topup" in x]
    assert len(b) == 1, esos["blockers"]
    assert "cannot be determined" in b[0]
    # DELETE is no remedy: the activity this run froze is redacted and stays in a recompute.
    from app.models import ActivityRecord
    with api.Session() as db:
        aid = db.query(ActivityRecord.id).filter(
            ActivityRecord.organisation_id == org.id,
            ActivityRecord.category == "r410a_topup").scalar()
    gone = org.ok(org.c.delete(f"/activities/{aid}", headers=org.h))
    assert gone["action"] == "redacted", gone
    pid = run_period(org, run)
    assert pid is not None
    again = org.report("esos", run_id=org.run(pid))
    assert again["carriers_unclassified"] == ["r410a_topup"]
    assert again["report_ready"] is False
    assert not any(_PERIOD in x for x in again["blockers"]), again["blockers"]
    # The remedy it prints is one the API takes, and it clears the blocker: void the
    # activity, upload it again under a category this build classifies, compute a new run.
    assert f"For activities {aid}, void each (POST /activities/{{activity_id}}/void" in b[0], b[0]
    assert "no route" not in b[0], b[0]
    org.ok(org.post(f"/activities/{aid}/void", {"reason": "refrigerant under a local name"}))
    org.upload([("2025-05-20", "refrigerant", "", "chiller", 12, "kg", "GB")], name="fix.csv")
    fixed = org.report("esos", run_id=org.run(pid))
    assert (fixed["carriers_unclassified"], fixed["report_ready"]) == ([], True), fixed
    assert fixed["total_energy_kwh"] == pytest.approx(_BASE_KWH)
    # The checklist reads the same verdict: the total is not the total it asks for.
    row = next(f for f in org.ok(org.get("/compliance/esos", run_id=run))["requirements"]
               if f["requirement"].startswith("Total energy consumption"))
    assert row["status"] == "missing" and row["incomplete_per"] == "carriers_unclassified"


def test_a_reported_carrier_the_build_cannot_convert_is_omitted_not_complete(api):  # noqa: F811
    """Gas in m3: its emissions are priced (a loaded per-m3 factor) and in Scope 1, but
    the build holds no calorific value, so its energy is not in the kWh total."""
    api.load_factors(_FACTORS)
    org = api.org("GasByVolume")
    org.consolidate()
    rows = [(f"2025-{m:02d}-15", "electricity", "", f"site electricity {m}", 10000, "kWh",
             "GB") for m in (1, 4, 7, 10)]
    rows.append(("2025-06-15", "gas", "", "boiler gas by meter volume", 3000, "m3", "GB"))
    org.upload(rows)
    p = org.period()
    org.screen(p)
    run = org.run(p)
    _assert_priced(org, run, 5)
    s1 = org.report("secr", run_id=run)["emissions_tco2e"]["scope1"]
    assert s1 == pytest.approx(3000 * 2.04 / 1000.0)          # the m3 factor priced it
    esos = org.report("esos", run_id=run)
    assert esos["total_energy_kwh"] == pytest.approx(40000.0)
    assert esos["carriers_omitted"] == ["gas"]
    assert esos["report_ready"] is False
    e = org.report("secr", run_id=run)["energy_use_kwh"]
    assert e["complete"] is False and e["carriers_omitted"] == {"gas": 1}


def test_every_own_operations_energy_figure_names_the_line_it_cannot_classify(api):  # noqa: F811
    """ESRS E1-5 and GRI 302-1 publish the own-operations (Scope 1/2) energy figure with
    `complete` null when a Scope 1/2 line's category is unclassified. Without the line's
    name beside it, the null named nothing, where SECR and EcoVadis name it.

    wood_pellets is not a category this build classifies; 20 t declared Scope 1 is priced
    at the loaded 50 kg/t, so Scope 1 = 20 x 50 = 1,000 kg. Energy: 2 x 10,000 kWh of
    electricity = 20 MWh."""
    api.load_factors("category,subcategory,unit,value,geography,year,gwp_set\n"
                     "wood_pellets,,t,50,GB,2024,AR6\n")
    org = api.org("Pellets")
    org.consolidate()
    org.upload([("2025-01-15", "electricity", "", "e1", 10000, "kWh", "GB"),
                ("2025-04-15", "electricity", "", "e4", 10000, "kWh", "GB"),
                ("2025-05-20", "wood_pellets", "", "boiler pellets", 20, "t", "GB")])
    org.ok(org.post("/activities/scope", scope="1", category="wood_pellets"))
    p = org.period()
    org.screen(p)
    run = org.run(p)
    _assert_priced(org, run, 3)
    s = org.ok(org.get("/results/summary", run_id=run))
    assert {b["scope"]: b["co2e"] for b in s["by_scope"]}["1"] == pytest.approx(1000.0)
    esrs = org.report("esrs_e1", run_id=run, net_revenue_millions=10,
                      revenue_period_days=365)["e1_5_energy_consumption"]
    gri = org.report("gri", run_id=run, intensity_denominator=4,
                     intensity_denominator_period_days=365)
    assert esrs["total_mwh"] == pytest.approx(20.0)
    assert gri["gri_302_1_energy"]["total_mwh"] == pytest.approx(20.0)
    assert gri["gri_302_3_energy_intensity"]["mwh_per_unit"] == pytest.approx(20.0 / 4)
    for name, e in (("E1-5", esrs), ("302-1", gri["gri_302_1_energy"]),
                    ("302-3", gri["gri_302_3_energy_intensity"])):
        assert (e["complete"], e["determinable"]) == (None, True), (name, e)
        assert e["carriers_omitted"] is None, (name, e)
        assert e.get("carriers_unclassified") == {"wood_pellets": 1}, (name, e)
    # The same verdict as the figures that already named it.
    assert org.report("secr", run_id=run)["energy_use_kwh"]["carriers_unclassified"] == \
        {"wood_pellets": 1}
