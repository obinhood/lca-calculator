"""The refusals and warnings of the market-based Scope 2 figure, and of the split between
scopes, that said "recompute" or "load the rate" and named no call: as `Case`s of
tests/recompute_cases_util.py, whose figures are by hand here too.

10,000 kWh of GB electricity throughout. A certificate of 4,000 kWh at zero leaves 6,000 at
the grid average, `g`, or at a residual mix of 0.30 kg/kWh once there is one.
"""
import json
import re
from urllib.parse import parse_qsl

from app.models import EmissionFactor, EmissionLineItem
from tests.recompute_cases_util import Case, before, over, void_and_upload
from tests.refusal_cases_util import POWER, edit, numbered, org
from tests.report_gates_util import ADMIN

MIX = 0.30
MARKET = "scope2.market_based"
FACTORS = "category,subcategory,unit,value,kg_co2,geography,year\n"   # all CO2: any GWP set


def mix(o, **params):
    """A residual mix put on file by the operator, of no stated GWP vintage unless given."""
    params = {"market": "GB", "year": 2025, "kg_co2e_per_kwh": MIX, "publisher": "AIB",
              **params}
    r = o.c.post("/reference/residual_mix_rates", headers={"X-Admin-Key": ADMIN},
                 params={k: v for k, v in params.items() if v is not None})
    assert r.status_code == 200, r.text


def certificate(o, kwh=4000):
    for gwp_set in ("AR5", "AR6"):          # a run applies the one of its own vintage
        o.ok(o.post("/market_instruments", instrument_type="rec", kg_co2e_per_kwh=0,
                    coverage_kwh=kwh, gwp_set=gwp_set, market="GB",
                    start_date="2025-01-01", end_date="2025-12-31"))


def holding(*rows, claims=False, attested=False, rate=None):
    """`rows`, and a certificate, an attested absence of a mix, or a rate on file."""
    def setup(api):
        o = org(api, *rows)
        if claims:
            certificate(o)
        if attested:
            mix(o, status="not_published", kg_co2e_per_kwh=None,
                publication="The regulator's letter of 12 May 2025 says none is published.")
        if rate is not None:
            mix(o, **rate)
        return o
    return setup


def bound_to(o, api, csv, *rows):
    """Upload `rows`, each bound to the factor of its description in `csv`."""
    api.load_factors(FACTORS + csv)
    o.upload(list(rows))
    with api.Session() as db:
        factors = {f.subcategory: f.id for f in db.query(EmissionFactor).filter_by(
            source="TEST_LOADER")}
    for a in o.ok(o.get("/activities"))["items"]:
        if a["description"] in factors:
            o.ok(o.post(f"/mappings/{a['id']}/override", factor_id=factors[a["description"]]))


def two_grids(api):
    """1,000 kWh at 0.8 kg and 1,000 at 0.1, a certificate for one of them."""
    o = api.org("Refused")
    o.consolidate()
    o.p = o.period()
    o.screen(o.p)
    bound_to(o, api, "electricity,dirty,kWh,0.8,0.8,GB,2025\nelectricity,clean,kWh,0.1,0.1,GB,2025\n",
             ("2025-02-15", "electricity", "dirty", "dirty", 1000, "kWh", "GB"),
             ("2025-02-16", "electricity", "clean", "clean", 1000, "kWh", "GB"))
    certificate(o, 1000)
    return o


def in_tonnes(api):
    """Electricity recorded by the kg of a factor that takes kg: no rate per kWh prices it."""
    o = org(api)
    bound_to(o, api, "electricity,heavy,kg,0.4,0.4,GB,2025\n",
             ("2025-02-16", "electricity", "heavy", "heavy", 1000, "kg", "GB"))
    mix(o)
    return o


def carrier_unsaid(api):
    """9,000 kWh in Scope 2 on a factor that names no carrier, beside a residual mix."""
    o = org(api)
    bound_to(o, api, "site energy,annex,kWh,0.2,0.2,GB,2025\n",
             ("2025-02-16", "energy bill", "", "annex", 9000, "kWh", "GB"))
    (bill,) = [a["id"] for a in o.ok(o.get("/activities"))["items"]
               if a["category"] == "energy bill"]
    o.ok(o.post("/activities/scope", scope=2, activity_ids=bill))
    mix(o)
    return o


def scope_unsaid(api):
    """9,000 kWh of a category no rule knows, bound to the grid factor."""
    o = org(api, POWER, ("2025-04-15", "mystery", "", "Annex", 9000, "kWh", "GB"))
    rows = {a["category"]: a for a in o.ok(o.get("/activities"))["items"]}
    o.ok(o.post(f"/mappings/{rows['mystery']['id']}/override",
                factor_id=rows["electricity"]["factor_id"]))
    mix(o)
    return o


def without(key):
    """`after`: the run's lines as one computed before they froze `key` has them."""
    def after(api, o, run):
        def change(db):
            for li in db.query(EmissionLineItem).filter_by(run_id=run):
                d = json.loads(li.details)
                d.pop(key, None)
                li.details = json.dumps(d)
        edit(api, change)
    return after


# --- doing what the text says -------------------------------------------------------------

def printed(text, path):
    """The parameters of the call of `path` the text prints, those it leaves blank too."""
    return dict(parse_qsl(re.search(re.escape(path) + r"\?([^)]*)\)", text)[1],
                          keep_blank_values=True))


def load_the_rate(o, text):
    asked = printed(text, "POST /reference/residual_mix_rates")
    assert {k for k, v in asked.items() if not v} == {"kg_co2e_per_kwh", "publisher"}, asked
    mix(o, **{**asked, "kg_co2e_per_kwh": MIX, "publisher": "AIB"})


def own_rates(text):
    """The parameters of each call for a rate of the supplier's own the text prints, one for
    each time the organisation states none of."""
    return [dict(parse_qsl(q, keep_blank_values=True))
            for q in re.findall(r"POST /market_instruments\?([\w=&.%-]*)", text)]


def state_our_own(o, text):
    assert own_rates(text), text
    for asked in own_rates(text):
        assert [k for k, v in asked.items() if not v] == ["kg_co2e_per_kwh"], asked
        o.ok(o.post("/market_instruments", **{**asked, "kg_co2e_per_kwh": MIX}))


def only_our_own(o, text):
    assert "/reference/" not in text, text              # it is attested that none is published
    state_our_own(o, text)


def rate_after(act):
    """`act`, then the rate the new run prices the load at."""
    def do(o, text):
        act(o, text)
        mix(o)
    return do


def nothing(o, text):
    assert "void" not in text and "/reference/" not in text, text


def bind_to_the_grid(o, text):
    factor = next(a["factor_id"] for a in o.ok(o.get("/activities"))["items"]
                  if a["category"] == "electricity")
    assert "/mappings/{activity_id}/override?factor_id=" in text
    for aid in numbered(text, "ind each of activities"):
        o.ok(o.post(f"/mappings/{aid}/override", factor_id=factor))


def declare_scope_2(o, text):
    assert "POST /activities/scope?scope=&activity_ids=" in text
    ids = numbered(text, "1, 2 or 3, of activities")
    done = o.ok(o.post("/activities/scope", scope=2, activity_ids=",".join(map(str, ids))))
    assert done["activities_updated"] == len(ids) == 1


NO_RATE = "no residual mix is on file"
SCOPE_2 = {
    "older than the residual mix": Case(
        holding(rate={}), "summary", "predates the Scope 2 residual-mix requirement", nothing,
        {MARKET: lambda g: 10000 * MIX}, before("scope2_residual_mix_version")),
    "older than the declared volume": Case(
        holding(claims=True, rate={}), "summary", "predates the Scope 2 declared-volume",
        nothing, {MARKET: lambda g: 6000 * MIX}, before("scope2_coverage_statement")),
    "electricity of no market": Case(
        over(POWER, spoil=("HQ", {"geo": None})), "summary", "has no market", rate_after(void_and_upload(POWER)),
        {MARKET: lambda g: 10000 * MIX}),
    "no rate beside a claim": Case(
        holding(claims=True), "summary", "you claim contractual instruments", load_the_rate,
        {MARKET: lambda g: 6000 * MIX}),
    "no rate beside a claim, our own": Case(
        holding(claims=True), "summary", "you claim contractual instruments", state_our_own,
        {MARKET: lambda g: 6000 * MIX}),
    "none published, beside a claim": Case(
        holding(claims=True, attested=True), "summary", "you claim contractual instruments",
        only_our_own, {MARKET: lambda g: 6000 * MIX}),
    "no rate": Case(holding(), "summary", NO_RATE, load_the_rate,
                    {MARKET: lambda g: 10000 * MIX}),
    "a rate of another vintage": Case(
        holding(rate={"gwp_set": "AR4"}), "summary", "a residual mix IS on file", load_the_rate,
        {MARKET: lambda g: 10000 * MIX}),
    # The certificate covers one site's 1,000 kWh; the other is priced at the mix.
    "which site the certificate covers": Case(
        two_grids, "summary", "ORDER-SENSITIVE", load_the_rate, {MARKET: lambda g: 1000 * MIX}),
    "electricity by the kg": Case(
        in_tonnes, "summary", "could not be converted to kWh", void_and_upload(
            ("2025-02-17", "electricity", "", "Annex", 9000, "kWh", "GB")),
        {MARKET: lambda g: 19000 * MIX}),
    "a carrier nothing names": Case(
        carrier_unsaid, "summary", "whose energy carrier nothing identifies", bind_to_the_grid,
        {MARKET: lambda g: 19000 * MIX, "scope2.location_based": lambda g: 19000 * g}),
}
SCOPES = {
    "a scope the engine assumed": Case(
        scope_unsaid, "secr", "scope was ASSUMED", declare_scope_2,
        {"scope2.location_based": lambda g: 19000 * g, MARKET: lambda g: 19000 * MIX}),
    "the note on an assumed scope": Case(
        scope_unsaid, "summary", "unrecognised and defaulted to Scope 3", declare_scope_2,
        {"scope2.location_based": lambda g: 19000 * g}),
    "lines that say nothing of their scope": Case(
        holding(), "secr", "predate the scope_source freeze", nothing,
        {"scope2.location_based": lambda g: 10000 * g}, without("scope_source")),
}
