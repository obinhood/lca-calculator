"""The refusals of single reports that said "recompute" and named no call, or the wrong one: as
`Case`s of tests/recompute_cases_util.py, whose figures are by hand here too.

10,000 kWh of GB electricity throughout, with a certificate of 4,000. 9,000 kWh more the
report could not count makes 19,000, of which the certificate covers 4,000: 21.05%.
"""
import json
import re
from urllib.parse import parse_qsl

from app.models import ActivityRecord, EmissionLineItem, RunScope3Declaration
from tests.recompute_cases_util import (Case, before, bind_the_grid, empty, over, upload,
                                         void_and_upload)
from tests.recompute_scope2_cases_util import (bind_to_the_grid, bound_to, carrier_unsaid,
                                                certificate, declare_scope_2, in_tonnes, nothing,
                                                printed)
from tests.refusal_cases_util import POSITION, POWER, WASTE, categorise, edit, numbered, org
from tests.report_gates_util import ADMIN, METHOD

SHARE = "esrs_e1:e1_5_energy_consumption.electricity_renewable_share_pct"
OF_19_MWH = {SHARE: lambda g: 21.05,                                    # 4,000 / 19,000
             "esrs_e1:e1_5_energy_consumption.total_mwh": lambda g: 19}


def beside_a_certificate(setup):
    def with_one(api):
        o = setup(api)
        certificate(o)
        return o
    return with_one


def by_another_name(scope):
    """9,000 kWh recorded as 'uk electricity', declared in `scope` and priced as electricity."""
    def setup(api):
        o = org(api)
        bound_to(o, api, "electricity,annex,kWh,0.2,0.2,GB,2025\n",
                 ("2025-02-16", "uk electricity", "", "annex", 9000, "kWh", "GB"))
        (annex,) = [a["id"] for a in o.ok(o.get("/activities"))["items"]
                    if a["category"] == "uk electricity"]
        o.ok(o.post("/activities/scope", scope=scope, activity_ids=annex))
        certificate(o)
        return o
    return setup


def says_no_carrier(api, o, run):
    """`after`: the annex's market line as the engine froze it while it knew the category
    'electricity' alone: no carrier and no allocation."""
    def change(db):
        for li in db.query(EmissionLineItem).join(
                ActivityRecord, ActivityRecord.id == EmissionLineItem.activity_id).filter(
                EmissionLineItem.run_id == run, EmissionLineItem.method == "market",
                ActivityRecord.description == "annex"):
            d = json.loads(li.details)
            li.details = json.dumps({k: v for k, v in d.items() if not k.startswith(
                ("kwh", "residual_mix", "allocations", "scope2_carrier"))})
    edit(api, change)


def only_a_guess(api):
    """9,000 kWh of a category no rule knows and nothing else, bound to the grid factor."""
    o = org(api, POWER, ("2025-04-15", "mystery", "", "Annex", 9000, "kWh", "GB"))
    rows = {a["category"]: a for a in o.ok(o.get("/activities"))["items"]}
    o.ok(o.post(f"/mappings/{rows['mystery']['id']}/override",
                factor_id=rows["electricity"]["factor_id"]))
    o.ok(o.post(f"/activities/{rows['electricity']['id']}/void",
                {"reason": "This site was sold before the period began."}))
    return o


def declare_it_bought(o, text):
    asked = printed(text, "POST /activities/scope")
    assert asked["scope"] == "2", asked
    assert o.ok(o.post("/activities/scope", **asked))["activities_updated"] == 1


ANNEX = ("2025-04-15", "mystery", "", "Annex", 500, "kWh", "GB")
ENERGY = {
    "a run that says no carrier": Case(
        by_another_name(2), "esrs_e1", "the electricity total leaves out lines that",
        nothing, OF_19_MWH, says_no_carrier),
    "a run that says no carrier, ESOS": Case(
        by_another_name(2), "esos", "carry energy that is not in this kWh total", nothing,
        {"esos:total_energy_kwh": lambda g: 19000}, says_no_carrier),
    "energy nothing identifies": Case(
        beside_a_certificate(carrier_unsaid), "esrs_e1", "nothing identifies the energy",
        bind_to_the_grid, OF_19_MWH),
    "electricity by the kg, of a share": Case(
        beside_a_certificate(in_tonnes), "esrs_e1", "recorded in a unit this build cannot",
        void_and_upload(("2025-02-17", "electricity", "", "Annex", 9000, "kWh", "GB")),
        OF_19_MWH),
    "bought electricity in Scope 1": Case(
        by_another_name(1), "esrs_e1", "names electricity and is in Scope 1", declare_it_bought,
        OF_19_MWH),
    "energy over a guessed scope": Case(
        only_a_guess, "esrs_e1", "cannot be measured from this run", declare_scope_2,
        {"esrs_e1:e1_5_energy_consumption.total_mwh": lambda g: 9}),
}
COVERAGE = {
    "half of it covered": Case(
        over(POWER, ANNEX), "cdp", "coverage is 50.0%", bind_the_grid,
        {"cdp:coverage.coverage_pct": lambda g: 100, "total_co2e": lambda g: 10500 * g}),
    "none of it": Case(
        empty, "sb253", "it shows are an absence of data", upload(POWER),
        {"total_co2e": lambda g: 10000 * g}),
}


# --- the Scope 3 screen -------------------------------------------------------------------

DENOMINATOR = "sbti_v2:significance.denominator_tco2e"
EXPOSURE = "scope3_ghgp.categories.15.financed_emissions."


def with_waste(screened):
    """1,000 kg of waste to landfill at 0.480 kg/kg: 0.48 t of Scope 3, in Cat 5 once it is
    said to be."""
    def setup(api):
        o = org(api, POWER, WASTE, screened=False)
        o.included = (5,)
        if screened:
            o.screen(o.p, included=o.included)
        else:
            o.ok(o.post("/activities/ghgp-categories", category="waste", ghgp_category=5))
        return o
    return setup


def decide_on_all(o, text):
    """Every category the text names, in the period it names."""
    if o.fresh != o.p:                          # opened as the text says, and screened
        return
    asked = printed(text, "POST /scope3/declarations")
    assert numbered(text, "categories") == list(range(1, 16)), text
    o.screen(int(asked["reporting_period_id"]), included=o.included)


def no_screen_kept(api, o, run):
    """`after`: the run as one computed before it froze its Scope 3 screen."""
    edit(api, lambda db: db.query(RunScope3Declaration).filter_by(run_id=run).delete())


def declare_the_gross(o, period):
    o.ok(o.post("/scope3/declarations", {"method_description": METHOD}, category=15,
                reporting_period_id=period, status="included", gross_exposure_total=1_500_000,
                gross_exposure_currency="USD"))


def in_two_currencies(api):
    """1,000,000 JPY and 100,000 NOK held against a gross exposure declared in USD."""
    o = org(api)
    declare_the_gross(o, o.p)
    for currency, amount in (("JPY", 1_000_000), ("NOK", 100_000)):
        o.ok(o.post("/finance/positions", as_of_date="2025-06-30", **{
            **POSITION, "currency": currency, "outstanding_amount": amount,
            "attribution_denominator": 10_000_000, "investee_name": currency}))
    return o


def load_both_rates(o, text):
    if o.fresh != o.p:
        declare_the_gross(o, o.fresh)
    asked = [dict(parse_qsl(q, keep_blank_values=True)) for q in
             re.findall(r"POST /reference/fx_rates\?([^,)]*)", text)]
    assert [a["base_currency"] for a in asked] == ["JPY", "NOK"], text
    for a, rate in zip(asked, (0.0075, 0.1)):
        r = o.c.post("/reference/fx_rates", headers={"X-Admin-Key": ADMIN},
                     params={**a, "rate": rate})
        assert r.status_code == 200, r.text


SCREEN = {
    "categories nobody decided on": Case(
        with_waste(screened=False), "sbti_v2", "cannot be shown to sit below 5%", decide_on_all,
        {DENOMINATOR: lambda g: 0.48}, gwp_sets=("AR6", "AR6")),
    "waste of no category": Case(
        with_waste(screened=True), "sbti_v2", "to a significant category", categorise,
        {DENOMINATOR: lambda g: 0.48}, gwp_sets=("AR6", "AR6")),
    "a run that kept no screen": Case(
        over(POWER), "sbti_v2", "This run predates frozen Scope 3 declarations", nothing,
        {"sbti_v2:significance.denominator_tco2e": lambda g: 0}, no_screen_kept),
    "a run of no category at all": Case(
        over(POWER), "scope3_inventory", "It has no Scope 3 completeness statement", nothing,
        {"scope3_inventory:disclosure_ready": lambda g: True}, before("ghgp_standard_version")),
    # 1,000,000 x 0.0075 + 100,000 x 0.1 = 17,500 USD, of 1,500,000.
    "exposure in two currencies": Case(
        in_two_currencies, "scope3_inventory", "FX rate is loaded for 2025", load_both_rates,
        {EXPOSURE + "exposure_covered": lambda g: 17_500,
         EXPOSURE + "pct_gross_exposure_covered": lambda g: 1.17}),
}
