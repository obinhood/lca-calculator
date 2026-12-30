"""The refusals a run's gates give, how each is reached, and how a reader does what it says.

`CASES`: (setup, the words that find the text, what it ended with as filed, what to do). A
setup returns (organisation, run); it writes past the API only where the API refuses the
state an older run holds. What to do reads its ids and parameters out of the text, so a text
that names the wrong ones fails.
"""
import json
import re

from app import main as main_mod
from app.models import ActivityRecord, CalculationRun, EmissionLineItem
from tests.report_gates_util import EQUITY, JUSTIFY, METHOD, OPERATIONAL

POWER = ("2025-02-15", "electricity", "", "HQ", 10000, "kWh", "GB")
WASTE = ("2025-03-15", "waste", "landfill_msw", "Skip", 1000, "kg", "GB")
WHY = "Checked against the supplier's invoice."
POSITION = dict(investee_name="Held", asset_class="listed_equity", outstanding_amount=100,
                data_quality_score=2, attribution_denominator=1000, investee_scope1_tco2e=10,
                currency="EUR", investee_scope2_tco2e=5)
FACTS = dict(equity_share_pct=40, financial_control=False, joint_financial_control=False,
             operational_control=True, in_consolidated_accounting_group=False)


# --- reading a refusal, and doing what it says ------------------------------------------

def texts(o, run):
    s = o.ok(o.get("/results/summary", run_id=run))
    gates = [s["consolidation"], (s.get("scope3_ghgp") or {}).get("completeness") or {},
             o.report("screening", run_id=run), o.report("scope3_inventory", run_id=run)]
    return sorted({t for g in gates for k in ("blockers", "warnings") for t in g.get(k) or []})


def refusal(o, run, words):
    found = [t for t in texts(o, run) if words in t]
    assert len(found) <= 1, found
    return found[0] if found else None


def pack(o, run):
    return o.ok(o.get("/assurance/evidence_pack", run_id=run))


ROUTES = {(m, r.path) for r in main_mod.app.routes for m in getattr(r, "methods", None) or ()}


def calls(text):
    return re.findall(r"\b(GET|POST|DELETE) (/[\w/{}-]+)", text)


def names_only_routes(text):
    """Every call the text prints is a route of the app; and it prints one."""
    assert calls(text), text
    for method, path in calls(text):
        shape = re.compile("^" + re.sub(r"/(\d+|\{\w+\})(?=/|$)", r"/\\{\\w+\\}", path) + "$")
        assert any(m == method and shape.match(p) for m, p in ROUTES), (method, path)


def compute(o, text, **known):
    """The run the text says to compute, by the parameters it names."""
    call = re.findall(r"POST /calculate/run with ([^)]*)\)", text)[-1]
    params = {**dict(re.findall(r"(\w+)=([\w.-]+)", call)), **known}
    return o.ok(o.post("/calculate/run", **params))["run"]["id"]


def numbered(text, before):
    """The ids listed after `before`."""
    listed = re.search(before + r" ([\d, ]+)", text)
    assert listed, (before, text)
    return [int(i) for i in listed[1].replace(",", " ").split()]


def edit(api, change):
    with api.Session() as db:
        change(db)
        db.commit()


def org(api, *rows, screened=True):
    o = api.org("Refused")
    o.consolidate()
    o.p = o.period()
    o.upload(list(rows or (POWER,)))
    if screened:
        o.screen(o.p)
    return o


# --- what each case sets up, and what its text says to do ---------------------------------

def of_a_joint_venture(approach, **facts):
    def setup(api):
        o = org(api)
        o.consolidate(approach, EQUITY)
        e = o.ok(o.post("/entities", name="JV", accounting_category="associate", **facts))["id"]
        o.ok(o.post("/activities/entity", entity_id=e))
        return o, o.run(o.p)
    return setup


def state_facts(o, text):
    entity, said = re.search(r"POST /entities/(\d+)/correct with ([^;]*?)\), then", text).groups()
    facts = {k: v for k, v in FACTS.items() if re.search(rf"\b{k}\b", said)}
    assert facts, text
    o.ok(o.post(f"/entities/{entity}/correct", {"reason": WHY, **facts}))


def dangling(api):
    """One activity points at no entity, beside one of the same category that is the Site's."""
    o = org(api, POWER, ("2025-04-15", "electricity", "", "Site", 500, "kWh", "GB"))
    site = o.ok(o.post("/entities", name="Site", accounting_category="subsidiary", **FACTS))
    first, second = sorted(a["id"] for a in o.ok(o.get("/activities"))["items"])
    o.ok(o.post("/activities/entity", entity_id=site["id"], activity_ids=str(second)))
    edit(api, lambda db: db.query(ActivityRecord).filter_by(
        id=first).update({"entity_id": 9999}))
    return o, o.run(o.p)


def attribute(o, text):
    assert "/entities/" not in text                     # 9999 is no entity to correct
    ids = re.search(r"entity_id=&activity_ids=([\d,]+)", text)[1]
    assert o.ok(o.post("/activities/entity", to_organisation=True,
                       activity_ids=ids))["updated"] == 1


def no_reason(api):
    o = api.org("Refused")
    o.p = o.period()
    o.upload([POWER])
    o.ok(o.post("/entities", name="Site", accounting_category="subsidiary", **FACTS))
    return o, o.run(o.p)


def give_reason(o, text):
    o.consolidate(re.search(r"consolidation\?approach=(\w+)", text)[1], OPERATIONAL)


def uncategorised(api):
    o = org(api, POWER, WASTE)
    return o, o.run(o.p)


def categorise(o, text):
    ids = re.search(r"ghgp-categories\?ghgp_category=&activity_ids=([\d,]+)", text)[1]
    assert o.ok(o.post("/activities/ghgp-categories", activity_ids=ids,
                       ghgp_category=5))["updated"] == 1


def clashing(api):
    o = org(api)
    o.ok(o.post("/activities/ghgp-categories", category="electricity", ghgp_category=3))
    return o, o.run(o.p)


def declare_scope(o, text):
    o.ok(o.post("/activities/scope", scope=3,
                activity_ids=re.search(r"scope=3&activity_ids=([\d,]+)", text)[1]))


def void_and_upload(row):
    def act(o, text):
        for aid in numbered(text, "activities"):
            o.ok(o.post(f"/activities/{aid}/void", {"reason": WHY}))
        o.upload([row], name="right.csv")
        if "/activities/screen" in text:
            o.ok(o.post("/activities/screen"))
    return act


def on_basis(token):
    def setup(api):
        o = org(api, POWER, WASTE)
        o.ok(o.post("/activities/ghgp-categories", category="waste", ghgp_category=12))
        o.ok(o.post("/scope3/declarations", {"method_description": METHOD}, category=12,
                    reporting_period_id=o.p, status="included",
                    **({"temporal_basis": token} if token else {})))
        return o, o.run(o.p)
    return setup


def redeclare(o, text):
    where = dict(re.findall(r"(\w+)=(\w+)", re.search(r"declarations\?([^)]*)\)", text)[1]))
    o.ok(o.post("/scope3/declarations", {"method_description": METHOD}, **where,
                temporal_basis=re.search(r"with temporal_basis (\w+)", text)[1]))


def admit_the_gap(o, text):
    where = dict(re.findall(r"(\w+)=(\w+)", re.search(r"declarations\?([^)]*)\)", text)[1]))
    where["status"] = re.search(r"with status=(not_measured) and a justification", text)[1]
    o.ok(o.post("/scope3/declarations", {"justification": JUSTIFY}, **where))


def twice(api):
    o = org(api, POWER, WASTE)
    o.ok(o.post("/activities/ghgp-categories", category="waste", ghgp_category=15))
    o.ok(o.post("/finance/positions", as_of_date="2025-06-30", **POSITION))
    return o, o.run(o.p)


def void_named(o, text):
    for aid in numbered(text, "activities"):
        o.ok(o.post(f"/activities/{aid}/void", {"reason": WHY}))


def held_at_the_end(o, text):
    """What was held in February 2026 is no figure of 2025: "financed_as_of=2026-02-28 or
    later" put it there, and cleared the refusal."""
    assert "financed_as_of" not in text, text
    day = re.search(r"POST /finance/positions with as_of_date=([\d-]+)\)", text)[1]
    assert day == "2025-12-31"
    o.ok(o.post("/finance/positions", as_of_date=day, **{**POSITION, "outstanding_amount": 80}))


def holding(as_of=None, **params):
    def setup(api):
        o = org(api)
        o.ok(o.post("/finance/positions", **({"as_of_date": as_of} if as_of else {}),
                    **POSITION))
        run = o.ok(o.post("/calculate/run", reporting_period_id=o.p, **params))["run"]["id"]
        return o, run
    return setup


def dated(o, text):
    assert "/finance/positions" in text
    o.ok(o.post("/finance/positions", as_of_date="2025-06-30", **POSITION))


def found(rows, spoil=None, dispose=None):
    """A run over rows the screen finds something in. `spoil` puts in what no upload takes."""
    def setup(api):
        o = org(api)
        o.upload(rows, name="more.csv")
        if spoil:
            edit(api, lambda db: db.query(ActivityRecord).filter_by(
                organisation_id=o.id, description=rows[0][3]).update(spoil))
        o.ok(o.post("/activities/screen"))
        if dispose:
            for aid in o.ok(o.get("/activities/findings"))["findings"]:
                o.ok(o.post(f"/activities/findings/{aid['id']}/dispose", {"note": WHY},
                            status=dispose, reason_code="corrected_at_source"))
        return o, o.run(o.p)
    return setup


def void_the_copy(o, text):
    o.ok(o.post(f"/activities/{numbered(text, 'activities')[-1]}/void", {"reason": WHY}))
    o.ok(o.post("/activities/screen"))


def accept(o, text):
    for f in numbered(text, "findings"):
        o.ok(o.post(f"/activities/findings/{f}/dispose", {"note": WHY},
                    status=re.search(r"dispose\?status=(\w+)", text)[1],
                    reason_code="accepted_immaterial"))
    o.ok(o.post("/activities/screen"))


def bind(o, text):
    rows = {a["id"]: a for a in o.ok(o.get("/activities"))["items"]}
    factor = next(a["factor_id"] for a in rows.values() if a["category"] == "electricity")
    for aid in numbered(text, "activities"):
        o.ok(o.post(f"/mappings/{aid}/override", factor_id=factor))
    o.ok(o.post("/activities/screen"))


def screen(o, text):
    assert "POST /activities/screen" in text
    o.ok(o.post("/activities/screen"))


def after_the_pass(api):
    o = org(api)
    o.ok(o.post("/activities/screen"))
    o.upload([WASTE], name="late.csv")
    return o, o.run(o.p)


def legacy(api):
    o = org(api)
    run = o.run(o.p)
    edit(api, lambda db: db.query(CalculationRun).filter_by(id=run).update(dict(
        boundary_version=None, consolidation_fingerprint=None, ghgp_standard_version=None)))
    return o, run


def of_an_older_policy(api):
    """A Cat 5 line accepted on a boundary the vocabulary rejects now."""
    o = org(api, POWER, WASTE)
    o.ok(o.post("/activities/ghgp-categories", category="waste", ghgp_category=5))
    run = o.run(o.p)

    def accepted(db):
        (line,) = db.query(EmissionLineItem).filter_by(run_id=run, scope="3")
        line.details = json.dumps({**json.loads(line.details), "ghgp_min_boundary_met": True,
                                   "ghgp_boundary_token": "cradle_to_gate"})
    edit(api, accepted)
    return o, run


def plain(api):
    o = org(api)
    return o, o.run(o.p)


def state_sector(o, text):
    assert "manufacturing" in o.get("/sectors").text
    o.ok(o.post("/organisations/profile", sector="manufacturing"))


def nothing(o, text):
    pass


SMALL = ("2025-05-15", "electricity", "", "Gate", 1, "kWh", "GB")
ODD = ("2025-04-15", "electricity", "", "Annex", 9000, "kWh", "GB")
UNKNOWN = ("2025-06-15", "mystery", "", "Unknown", 500, "kWh", "GB")
PRICED = ("2025-06-15", "mystery", "", "Unknown", 500.0, "kWh", "GB")

CASES = {
    "share under equity share": (
        of_a_joint_venture("equity_share"), "UNRESOLVED share",
        "the boundary cannot be disclosed; assert the missing fact", state_facts),
    "operational control not stated": (
        of_a_joint_venture("operational_control"), "UNRESOLVED share",
        "the boundary cannot be disclosed; assert the missing fact", state_facts),
    "no control stated under financial control": (
        of_a_joint_venture("financial_control"), "UNRESOLVED share",
        "the boundary cannot be disclosed; assert the missing fact", state_facts),
    "joint control not stated": (
        of_a_joint_venture("financial_control", financial_control=False), "UNRESOLVED share",
        "the boundary cannot be disclosed; assert the missing fact", state_facts),
    "accounting group not stated": (
        of_a_joint_venture("operational_control", operational_control=True),
        "no financial-statement", "the consolidated accounting group and other investees",
        state_facts),
    "an entity that does not exist": (
        dangling, "does not exist", "cannot be attributed; fix the activity attribution",
        attribute),
    "its accounting group": (
        dangling, "no financial-statement",
        "the consolidated accounting group and other investees", attribute),
    "no reason for the approach": (
        no_reason, "without a reason for the choice",
        "so the approach determines the reported figures", give_reason),
    "a line with no category": (
        uncategorised, "carry no GHGP category",
        "attributed to a category; set activities.ghgp_category", categorise),
    "a category in Scope 2, declared Scope 3": (
        clashing, "carry no GHGP category",
        "attributed to a category; set activities.ghgp_category", declare_scope),
    "a category in Scope 2, uploaded without": (
        clashing, "carry no GHGP category",
        "attributed to a category; set activities.ghgp_category", void_and_upload(ODD)),
    "no temporal basis": (
        on_basis(None), "TEMPORAL BASIS",
        "Declare one of ['other', 'period_actual_eol_processed', 'sold_cohort_expected_eol']",
        redeclare),
    "a basis that does not conform": (
        on_basis("period_actual_eol_processed"), "NON-CONFORMING temporal basis",
        "or declare the category not_measured and disclose the gap honestly", redeclare),
    "a basis that does not conform, the gap admitted": (
        on_basis("period_actual_eol_processed"), "NON-CONFORMING temporal basis",
        "or declare the category not_measured and disclose the gap honestly", admit_the_gap),
    "category 15 twice": (
        twice, "BOTH activity-derived lines", "or remove the activity-derived Cat 15 lines",
        void_named),
    "positions not evaluated": (
        holding("2025-06-30", include_financed=False), "did not evaluate financed emissions",
        "recompute with financed emissions included", nothing),
    "a cut-off before every position": (
        holding("2025-06-30", financed_as_of="2025-01-31"), "excluded every financed position",
        "recompute with a valid as_of (check the positions' as_of dates)", nothing),
    "every position after the period": (
        holding("2026-02-28"), "excluded every financed position",
        "recompute with a valid as_of (check the positions' as_of dates)", held_at_the_end),
    "a position with no date": (
        holding(), "excluded every financed position",
        "recompute with a valid as_of (check the positions' as_of dates)", dated),
    "a blocking finding, corrected": (
        found([ODD], {"quantity": -5.0}), "blocking finding(s) were open",
        "until corrected or explicitly dispositioned", void_and_upload(ODD)),
    "a blocking finding, accepted": (
        found([ODD], {"quantity": -5.0}), "blocking finding(s) were open",
        "until corrected or explicitly dispositioned", accept),
    "misstatement over materiality": (
        found([POWER, SMALL]), "exceeds the 5.0% materiality",
        "has the practitioner revise the plan at this point", void_the_copy),
    "misstatement unknown, row voided": (
        found([ODD], {"unit": "furlong"}), "cannot be determined: 1 uncorrected",
        "this statement is the final record for it", void_and_upload(ODD)),
    "misstatement unknown, row priced": (
        found([UNKNOWN, PRICED]), "cannot be determined: 1 uncorrected",
        "this statement is the final record for it", bind),
    "marked corrected, and not": (
        found([POWER, SMALL], dispose="corrected"), "marked corrected are counted",
        "this statement is the final record for it", void_the_copy),
    "never screened": (
        plain, "no screening pass was recorded",
        "this statement is the final record for it", screen),
    "changed since the screen": (
        after_the_pass, "after the screening pass of",
        "this statement is the final record for it", screen),
    "an older boundary policy": (
        of_an_older_policy, "policy DRIFT",
        "recompute if you intend to file on the current methodology", nothing),
    "no sector": (
        plain, "no sector prior", "set a sector (GET /sectors) and recalculate to apply it",
        state_sector),
}
