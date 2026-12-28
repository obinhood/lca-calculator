"""Binding a contractual factor to a Scope 2 line says at once that no run will price it.

A run refuses such a line (resolver_rules.location_refusal, CC-06), and the four requests
that leave a line in that state answered 200 with nothing said. Measured on 4588278c: an
override of a utility's 0.02 kg/kWh onto 1,000 kWh of electricity returned the binding and
no more, and the next run had 1 data error and a total of 0. The binding still stands, as a
warning: the scope can be declared later, and so can the binding be changed.
"""
from app.models import ActivityRecord
from tests.resolver_util import live, migrated  # noqa: F401  (fixtures)
from tests.test_pact_factor import _doc

LINE = "2026-06-01,{0},,{1},1000,kWh,GB"


def _exclusions(live, hdr):
    return {e["activity_id"]: e["error"] for e in live.run(hdr)["exclusions"]}


def test_an_override_says_what_the_run_will_and_the_remedy_works(live):  # noqa: F811
    hdr, _ = live.org("Override")
    grid = live.factor("electricity", 0.17, year=2026)
    # Stored by an earlier load, in its publisher's spelling.
    utility = live.factor("electricity", 0.02, method="Supplier_Specific", source="UTILITY_X")
    live.upload(hdr, LINE.format("electricity", "bill"), LINE.format("freight", "scope 3"))
    aid = live.row("bill")["id"]
    said = live.post(hdr, f"/mappings/{aid}/override", factor_id=utility)
    assert (said["factor_id"], said["mapping_status"]) == (utility, "overridden")
    assert said.get("warnings") == [_exclusions(live, hdr)[aid]]
    assert f"factor {utility} states a Supplier_Specific rate" in str(said.get("warnings"))
    # CONTROLS: the same factor on a Scope 3 line, and the grid average on this one, which
    # is the remedy the warning prints. The replaced factor is not the one described.
    other = live.row("scope 3")["id"]
    assert live.post(hdr, f"/mappings/{other}/override", factor_id=utility).get("warnings") == []
    assert live.post(hdr, f"/mappings/{aid}/override", factor_id=grid).get("warnings") == []
    live.post(hdr, "/market_instruments", instrument_type="supplier_specific",
              kg_co2e_per_kwh=0.02, coverage_kwh=1000, market="GB",
              start_date="2026-01-01", end_date="2026-12-31")
    body = live.run(hdr)
    assert (body["exclusions"], body["scope2"]["location_based"]) == ([], 170.0)


def test_an_approval_says_it_of_a_line_declared_scope_2_since_the_suggestion(live):  # noqa: F811
    hdr, _ = live.org("Approve")
    # Another geography: suggested, not bound.
    supply = live.factor("utility_supply", 0.02, geography="FR", year=2026,
                         method="supplier_specific")
    live.upload(hdr, LINE.format("utility_supply", "bill"),
                LINE.format("utility_supply", "stays scope 3"))
    row = live.row("bill")
    assert (row["status"], row["suggested"], row["factor_id"]) == ("needs_review", supply, None)
    declared = live.post(hdr, "/activities/scope", scope="2", activity_ids=str(row["id"]))
    # A suggestion is no binding: there is nothing to say of it until it is approved.
    assert (declared.get("warnings"), declared.get("activities_warned")) == ([], 0)
    said = live.post(hdr, f"/mappings/{row['id']}/approve")
    assert said["mapping_status"] == "approved"
    assert said.get("warnings") == [_exclusions(live, hdr)[row["id"]]]
    other = live.row("stays scope 3")["id"]
    assert live.post(hdr, f"/mappings/{other}/approve").get("warnings") == []


def test_binding_a_footprint_names_each_scope_2_line_it_cannot_price(live):  # noqa: F811
    hdr, _ = live.org("PACT")
    imported = live.client.post("/pact/footprints/import", headers=hdr, json=_doc(
        pcf={"declaredUnitOfMeasurement": "kilowatt hour",
             "productMassPerDeclaredUnit": "0"}))
    assert imported.status_code == 200, imported.text
    made = live.post(hdr, f"/pact/footprints/{imported.json()['id']}/materialise")
    live.upload(hdr, LINE.format("electricity", "bill"), LINE.format("software", "hosting"))
    bill, hosting = live.row("bill")["id"], live.row("hosting")["id"]
    said = live.post(hdr, f"/pact/factors/{made['factor_id']}/bind",
                     activity_ids=f"{bill},{hosting}")
    assert sorted(said["activity_ids"]) == sorted([bill, hosting])
    assert said.get("warnings") == [f"activity {bill}: {_exclusions(live, hdr)[bill]}"]
    assert said.get("activities_warned") == 1
    said = live.post(hdr, f"/pact/factors/{made['factor_id']}/bind", activity_ids=str(hosting))
    assert (said.get("warnings"), said.get("activities_warned")) == ([], 0)


def test_declaring_scope_2_names_the_lines_already_bound_to_a_suppliers_rate(live):  # noqa: F811
    """60 lines bound as Scope 3 and one on an average factor. All 61 are declared, the
    first 50 of the 60 are named, as other lists here are, and the count says 60."""
    hdr, _ = live.org("Declare")
    supply = live.factor("utility_supply", 0.02, method="hybrid", year=2026)
    live.factor("average_supply", 0.17, year=2026)
    live.upload(hdr, *[LINE.format("utility_supply", f"bill {i}") for i in range(60)],
                LINE.format("average_supply", "average"))
    bills = [live.row(f"bill {i}")["id"] for i in range(60)]
    assert live.row("bill 0")["factor_id"] == supply
    by_id = ",".join(map(str, [*bills, live.row("average")["id"]]))
    # CONTROL: on Scope 3 the supplier's rate prices the line.
    said = live.post(hdr, "/activities/scope", scope="3", activity_ids=by_id)
    assert (said.get("warnings"), said.get("activities_warned")) == ([], 0)
    said = live.post(hdr, "/activities/scope", scope="2", activity_ids=by_id)
    assert (said["scope"], said["activities_updated"], said.get("activities_warned")) == ("2", 61, 60)
    refused = _exclusions(live, hdr)
    assert sorted(refused) == sorted(bills)
    assert said.get("warnings") == [f"activity {i}: {refused[i]}" for i in sorted(bills)[:50]]
    # No binding was changed, by the declaration or by the warning.
    with live.Session() as db:
        assert {(a.factor_id, a.mapping_status) for a in db.query(ActivityRecord).filter(
            ActivityRecord.id.in_(bills))} == {(supply, "auto")}


def test_clearing_a_declaration_reads_the_scope_the_run_will_derive(live):  # noqa: F811
    """'electricity' is Scope 2 by rule. Declared Scope 3 and bound to a supplier's rate,
    it is Scope 2 again once the declaration is cleared."""
    hdr, _ = live.org("Unset")
    utility = live.factor("electricity", 0.02, method="supplier_specific", year=2026)
    live.upload(hdr, LINE.format("electricity", "bill"))
    aid = live.row("bill")["id"]
    live.post(hdr, "/activities/scope", scope="3", activity_ids=str(aid))
    assert live.post(hdr, f"/mappings/{aid}/override", factor_id=utility).get("warnings") == []
    said = live.post(hdr, "/activities/scope", scope="unset", activity_ids=str(aid))
    assert said.get("warnings") == [f"activity {aid}: {_exclusions(live, hdr)[aid]}"]


def test_the_factor_described_is_the_one_being_bound(live):  # noqa: F811
    """A request that has read the line's old factor holds it on the line until it
    commits. What is said is of the new one."""
    from app.services.mapping_decision import binding_warnings
    hdr, _ = live.org("Held")
    grid = live.factor("electricity", 0.17, year=2026)
    utility = live.factor("electricity", 0.02, method="supplier_specific", source="UTILITY_X")
    live.upload(hdr, LINE.format("electricity", "bill"))
    with live.Session() as db:
        a = db.get(ActivityRecord, live.row("bill")["id"])
        assert a.factor.id == grid
        a.factor_id = utility
        assert f"factor {utility} states" in str(binding_warnings(db, a))
        db.rollback()
