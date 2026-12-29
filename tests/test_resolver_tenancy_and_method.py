"""The resolver never binds a factor the method, the tenancy or the buyer has not chosen.

* CC-06. The resolver ranked every category by the Scope 3 method hierarchy, so a
  supplier-specific (or hybrid) electricity row outranked the grid average and priced the
  LOCATION-based Scope 2 figure. Location-based is the grid average; a supplier's rate
  reaches Scope 2 only as a market instrument.
* JT-3. A supersession hid its target from every tenant, whoever recorded it: a platform
  row superseding a tenant's own factor hid it from its owner, and a tenant's row
  superseding a platform factor hid it from everyone. Only a supersession within one
  owner's rows counts now.
* pact-numbers-02. A materialised PACT footprint was bound automatically, at basis exact,
  by any upload on its key; given a buyer-side subcategory that key no longer names the
  supplier, so ACME's figure landed on BASF's and Sabic's purchases. A footprint is now
  bound only by POST /pact/factors/{id}/bind (or a person approving it): a row naming the
  supplier is offered it for review, and nothing else is.

Each case is paired with a control that differs in the cause alone.
"""
import pytest

from app.models import EmissionFactor
from tests.resolver_util import live, migrated  # noqa: F401  (fixtures)
from tests.test_pact_factor import _doc


def _footprint(live, hdr, **materialise):
    """ACME's footprint (4.2 kg/kg, DE) imported and materialised; the factor's id."""
    imp = live.client.post("/pact/footprints/import", headers=hdr, json=_doc())
    assert imp.status_code == 200, imp.text
    return live.post(hdr, f"/pact/footprints/{imp.json()['id']}/materialise",
                     **materialise)["factor_id"]


# --- CC-06: location-based Scope 2 is the grid average ----------------------------------------

def test_location_based_scope2_is_never_priced_from_a_supplier_rate(live):
    hdr, _ = live.org("Grid")
    grid = live.factor("electricity", 0.17)
    live.factor("electricity", 0.02, method="supplier_specific", source="UTILITY_X")
    live.factor("electricity", 0.06, method="hybrid", source="HYBRID")
    # CONTROL, the cause varied: a Scope 3 category still prefers supplier-specific data.
    live.factor("freight", 0.1, unit="tkm")
    carrier = live.factor("freight", 0.05, unit="tkm", method="supplier_specific")
    live.upload(hdr, "2025-06-01,electricity,,site power,10000,kWh,GB",
                "2025-06-01,freight,,haulage,1000,tkm,GB")
    assert live.row("site power")["factor_id"] == grid
    assert live.row("haulage")["factor_id"] == carrier
    # The supplier's rate reaches the market figure as what it is: a contractual instrument.
    live.post(hdr, "/market_instruments", instrument_type="supplier_specific",
              kg_co2e_per_kwh=0.02, coverage_kwh=10000, market="GB",
              start_date="2025-01-01", end_date="2025-12-31")
    s2 = live.run(hdr)["scope2"]
    assert s2["location_based"] == pytest.approx(10000 * 0.17)
    assert s2["market_based"] == pytest.approx(10000 * 0.02)


def _supplier_rate(live, hdr, kwh):
    live.post(hdr, "/market_instruments", instrument_type="supplier_specific",
              kg_co2e_per_kwh=0.02, coverage_kwh=kwh, market="GB",
              start_date="2025-01-01", end_date="2025-12-31")


def test_a_contractual_factor_never_prices_location_based_scope2_however_it_was_bound(live):
    """The second verifier's cases: bound by hand, and bound at upload as Scope 3 and
    declared Scope 2 afterwards. The run refuses the line and says how to price it."""
    hdr, _ = live.org("Bound by hand")
    grid = live.factor("electricity", 0.17)
    utility = live.factor("electricity", 0.02, method="supplier_specific", source="UTILITY_X")
    supply = live.factor("utility_supply", 0.02, method="supplier_specific", source="UTILITY_X")
    power = live.factor("power", 0.17)
    live.factor("power", 0.02, method="supplier_specific", source="UTILITY_X")
    live.upload(hdr, "2025-06-01,electricity,,overridden,10000,kWh,GB",
                # No scope rule names it: Scope 3 at upload, Scope 2 once declared so.
                "2025-06-01,utility_supply,,declared later,10000,kWh,GB",
                # CONTROL, the cause varied: the same supplier rate on a Scope 3 line.
                "2025-06-01,utility_supply,,scope 3 supply,10000,kWh,GB",
                "2025-06-01,power,,power bill,10000,kWh,GB")
    # 'power' is purchased electricity by the scope rules, so no supplier rate binds it.
    assert live.row("power bill")["factor_id"] == power
    assert live.row("declared later")["factor_id"] == supply
    live.post(hdr, f"/mappings/{live.row('overridden')['id']}/override", factor_id=utility)
    live.post(hdr, "/activities/scope", scope="2",
              activity_ids=str(live.row("declared later")["id"]))
    body = live.run(hdr)
    # 10,000 kWh 'power' at the 0.17 grid average; neither refused line is in Scope 2.
    assert body["scope2"]["location_based"] == pytest.approx(10000 * 0.17)
    reasons = {e["activity_id"]: e["error"] for e in body["exclusions"]}
    for d in ("overridden", "declared later"):
        aid = live.row(d)["id"]
        assert "location-based Scope 2" in reasons[aid], (d, reasons)
        assert f"/mappings/{aid}/override" in reasons[aid], reasons[aid]
        assert "/market_instruments" in reasons[aid], reasons[aid]
    assert body["partial_reasons"] == {"data_errors": 2}, body["partial_reasons"]
    # CONTROL: on Scope 3 the supplier's rate prices the line: 10,000 x 0.02.
    assert {r["scope"]: r["co2e"] for r in body["by_scope"]} == pytest.approx(
        {"2": 10000 * 0.17, "3": 10000 * 0.02})
    # The printed remedy is one the API accepts: the grid factor, the rate as an instrument.
    for d in ("overridden", "declared later"):
        live.post(hdr, f"/mappings/{live.row(d)['id']}/override", factor_id=grid)
    _supplier_rate(live, hdr, 20000)
    body = live.run(hdr)
    assert body["exclusions"] == [], body["exclusions"]
    # Location: 30,000 kWh x 0.17. Market: 20,000 kWh at the supplier's 0.02, and the
    # 'power' bill's 10,000 kWh at its grid average (no residual mix is published).
    assert (body["scope2"]["location_based"], body["scope2"]["market_based"]) == \
        pytest.approx((30000 * 0.17, 20000 * 0.02 + 10000 * 0.17))


def test_a_contractual_method_is_recognised_however_it_is_cased(live):
    """A factor loaded before methods were stored in one spelling can say
    'Supplier_Specific', and it is a supplier's rate too: never bound to Scope 2, never
    pricing it, and ranked first on Scope 3."""
    hdr, _ = live.org("Cased")
    grid = live.factor("electricity", 0.17)
    cased = live.factor("electricity", 0.02, method="Supplier_Specific", source="UTILITY_X")
    # Written before the average, so only its method can rank it first on Scope 3.
    carrier = live.factor("freight", 0.05, unit="tkm", method="Supplier_Specific")
    live.factor("freight", 0.1, unit="tkm")
    live.upload(hdr, "2025-06-01,electricity,,auto line,10000,kWh,GB",
                "2025-06-01,electricity,,hand line,10000,kWh,GB",
                "2025-06-01,freight,,haulage,1000,tkm,GB")
    assert live.row("auto line")["factor_id"] == grid
    assert live.row("haulage")["factor_id"] == carrier
    hand = live.row("hand line")["id"]
    live.post(hdr, f"/mappings/{hand}/override", factor_id=cased)
    body = live.run(hdr)
    assert body["scope2"]["location_based"] == pytest.approx(10000 * 0.17)
    assert [e["activity_id"] for e in body["exclusions"]] == [hand], body["exclusions"]


# --- the resolver reads Scope 2 as the run will ------------------------------------------------

def test_a_scope3_category_naming_electricity_keeps_its_supplier_data(live):
    """'electric_car' (no scope rule: assumed Scope 3) and DESNZ's 'managed assets-
    electricity' (Scope 3 by rule) are not Scope 2 energy. Read as such, they lost their
    supplier-specific factor, and the Global fallback sent the GB one to review."""
    hdr, _ = live.org("Electric Scope 3")
    lease = live.factor("electric_car", 0.08, unit="km", method="supplier_specific")
    live.factor("electric_car", 0.12, unit="km")
    lessor = live.factor("managed assets- electricity", 0.05, method="supplier_specific")
    live.factor("managed assets- electricity", 0.30, geography="Global")
    live.upload(hdr, "2025-06-01,electric_car,,pool car,1000,km,GB",
                "2025-06-01,managed assets- electricity,,leased site,1000,kWh,GB")
    for d, fid in (("pool car", lease), ("leased site", lessor)):
        row = live.row(d)
        assert (row["factor_id"], row["basis"], row["status"]) == (fid, "exact", "auto"), row
    # 1000 km x 0.08 + 1000 kWh x 0.05, all of it Scope 3.
    by_scope = {r["scope"]: r["co2e"] for r in live.run(hdr)["by_scope"]}
    assert by_scope == pytest.approx({"3": 1000 * 0.08 + 1000 * 0.05})


def test_scope2_energy_never_auto_binds_a_global_factor_however_it_is_named(live):
    """A Global grid factor overstates or understates a national grid, so it is only ever
    suggested: for Scope 2 energy under any name, and for the geo-sensitive categories."""
    hdr, _ = live.org("Global")
    uk = live.factor("UK electricity", 0.2, geography="Global")       # Scope 2 by rule
    gen = live.factor("electricity_generation", 0.3, geography="Global")  # geo-sensitive
    diesel = live.factor("diesel", 0.25, geography="Global")          # CONTROL: combustion
    live.upload(hdr, "2025-06-01,UK electricity,,uk power,1000,kWh,GB",
                "2025-06-01,electricity_generation,,generation,1000,kWh,GB",
                "2025-06-01,diesel,,generator fuel,1000,kWh,GB")
    got = {d: (live.row(d)["status"], live.row(d)["factor_id"] or live.row(d)["suggested"],
               live.row(d)["basis"]) for d in ("uk power", "generation", "generator fuel")}
    assert got == {"uk power": ("needs_review", uk, "global_geo_sensitive"),
                   "generation": ("needs_review", gen, "global_geo_sensitive"),
                   "generator fuel": ("auto", diesel, "exact_global")}, got


# --- JT-3: a supersession counts only within one owner's rows ---------------------------------

def _superseding(live, org_id, subcategory):
    """A replacement row and the row it supersedes, both owned by `org_id` (None: the
    platform). The superseded row is written second, so it would win the resolver's
    id-descending tie-break if the supersession were not honoured."""
    def row(value):
        return EmissionFactor(source="REF", version=str(value), geography="GB", year=2025,
                              category="waste", subcategory=subcategory, unit="kg",
                              gwp_set="AR6", value=value, method_type="average_data",
                              organisation_id=org_id)
    new = live.add(row(0.4))[0]
    old = live.add(row(0.3))[0]
    with live.Session() as db:
        db.get(EmissionFactor, new).supersedes_id = old
        db.commit()
    return new, old


def test_a_tenants_row_superseding_a_platform_factor_hides_it_from_nobody(live):
    a_hdr, alpha_id = live.org("Alpha")
    b_hdr, _ = live.org("Beta")
    landfill = live.factor("waste", 0.5, subcategory="landfill_msw", unit="kg")
    beta = _footprint(live, b_hdr)
    with live.Session() as db:        # stored corrupt input: no writer of ours makes it
        db.get(EmissionFactor, beta).supersedes_id = landfill
        db.commit()
    # CONTROLS, the cause varied: a supersession within ONE owner's rows still hides —
    # the platform's own, and Alpha's own.
    platform_new, _ = _superseding(live, None, "incineration")
    own_new, _ = _superseding(live, alpha_id, "composting")
    live.upload(a_hdr, "2025-06-01,waste,landfill_msw,skip,100,kg,GB",
                "2025-06-01,waste,incineration,burnt,100,kg,GB",
                "2025-06-01,waste,composting,rotted,100,kg,GB")
    assert (live.row("skip")["factor_id"], live.row("skip")["basis"]) == (landfill, "exact")
    assert live.row("burnt")["factor_id"] == platform_new
    assert live.row("rotted")["factor_id"] == own_new


def test_a_platform_row_superseding_a_tenants_factor_leaves_it_to_its_owner(live):
    """JT-3's own shape: an operator load named PACT recorded a platform row superseding
    Alpha's received footprint, which Alpha's resolver then never offered again."""
    a_hdr, _ = live.org("Alpha")
    alpha = _footprint(live, a_hdr)
    with live.Session() as db:
        mine = db.get(EmissionFactor, alpha)
        db.add(EmissionFactor(source="PACT", version="operator-1", geography="DE",
                              year=2025, category=mine.category, subcategory=mine.subcategory,
                              unit="kg", gwp_set="AR6", value=0.5,
                              method_type="average_data", supersedes_id=alpha))
        db.commit()
        key = (mine.category, mine.subcategory)
    live.upload(a_hdr, f"2027-03-01,{key[0]},{key[1]},named purchase,100,kg,DE")
    row = live.row("named purchase")
    assert (row["status"], row["suggested"], row["factor_id"]) == (
        "needs_review", alpha, None), row


# --- pact-numbers-02: a supplier's footprint is bound by the buyer, not by a match ------------

def test_a_footprint_under_a_buyer_side_key_prices_only_what_the_buyer_binds(live):
    rows = ("2025-06-15,polymer,PP,ACME polypropylene,100,kg,DE",
            "2025-06-16,polymer,PP,BASF polypropylene,100,kg,DE",
            "2025-06-17,polymer,PP,Sabic polypropylene,100,kg,DE")
    avg = live.factor("polymer", 1.9, subcategory="PP", geography="DE", unit="kg")
    totals = {}
    for org, materialised in (("Buyer", True), ("Control", False)):
        hdr, _ = live.org(org)
        fid = _footprint(live, hdr, category="polymer", subcategory="PP") if materialised \
            else None
        body = live.upload(hdr, *(r.replace("polypropylene", f"{org} PP") for r in rows))
        assert body["mapping"] == {"auto": 3, "needs_review": 0, "unmapped": 0}, body
        bound = {live.row(f"{who} {org} PP")["factor_id"] for who in ("ACME", "BASF", "Sabic")}
        assert bound == {avg}, (org, bound, fid)
        totals[org] = live.run(hdr)
    # 3 x 100 kg x 1.9, with or without the footprint: an upload never chose it.
    for org in totals:
        assert totals[org]["total_co2e"] == pytest.approx(570.0), org
        assert totals[org]["method_split"]["primary_data_share_pct"] == 0.0, org
    # The buyer binds the one purchase that IS ACME's product: 100 x 4.2 + 200 x 1.9.
    hdr, _ = live.org("Binder")
    fid = _footprint(live, hdr, category="polymer", subcategory="PP")
    live.upload(hdr, *(r.replace("polypropylene", "Binder PP") for r in rows))
    live.post(hdr, f"/pact/factors/{fid}/bind",
              activity_ids=str(live.row("ACME Binder PP")["id"]))
    assert live.run(hdr)["total_co2e"] == pytest.approx(100 * 4.2 + 200 * 1.9)


def test_a_buyer_side_key_alone_is_never_matched_to_the_footprint(live):
    """With no reference factor at all, the rows wait unmapped: polymer/PP names no
    supplier, so nothing in the row says it is ACME's product."""
    hdr, _ = live.org("Lonely")
    fid = _footprint(live, hdr, category="polymer", subcategory="PP")
    body = live.upload(hdr, "2025-06-16,polymer,PP,BASF polypropylene,100,kg,DE")
    row = live.row("BASF polypropylene")
    assert (row["factor_id"], row["suggested"]) == (None, None), (row, fid)
    assert body["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 1}, body


def test_a_row_naming_the_supplier_is_offered_its_footprint_for_review(live):
    hdr, _ = live.org("Named")
    fid = _footprint(live, hdr)                 # defaults: product name / supplier name
    with live.Session() as db:
        f = db.get(EmissionFactor, fid)
        cat, sub = f.category, f.subcategory
    assert (cat, sub) == ("acmepp 1234", "Acme Chemicals GmbH")
    body = live.upload(hdr, f"2027-03-01,{cat},{sub},ACME order,100,kg,DE",
                       # CONTROL, the cause varied: the same product line, another supplier.
                       f"2027-03-01,{cat},Other Mill SpA,other order,100,kg,DE")
    assert body["mapping"] == {"auto": 0, "needs_review": 1, "unmapped": 1}, body
    row = live.row("ACME order")
    assert (row["status"], row["factor_id"], row["suggested"], row["basis"]) == (
        "needs_review", None, fid, "supplier_footprint"), row
    assert row["confidence"] < 0.95
    other = live.row("other order")
    assert (other["factor_id"], other["suggested"]) == (None, None), other
    # A person's approval binds it, and only then does the run carry the supplier's figure.
    assert live.run(hdr)["total_co2e"] == 0.0
    live.post(hdr, f"/mappings/{row['id']}/approve")
    run = live.run(hdr)
    assert run["total_co2e"] == pytest.approx(100 * 4.2)
    # Primary data at the footprint's declared primaryDataShare (pact_quality), not 100.
    assert run["method_split"]["primary_data_share_pct"] == float(
        _doc()["pcf"]["primaryDataShare"])


def test_holding_a_footprint_never_takes_an_exact_reference_factor_off_a_line(live):
    """A reference factor published under the row's own key binds it, as it does for a
    tenant holding no footprint: the footprint is offered only where nothing exact is, and
    the line is never left unpriced, waiting for review, because its supplier sent one."""
    ref = live.factor("acmepp 1234", 3.0, subcategory="Acme Chemicals GmbH", geography="DE",
                      unit="kg", year=2027)
    got = {}
    for org, holds in (("Holder", True), ("Without", False)):    # the cause, varied
        hdr, _ = live.org(org)
        if holds:
            _footprint(live, hdr)
        body = live.upload(hdr, f"2027-03-01,acmepp 1234,Acme Chemicals GmbH,{org} order,"
                                "100,kg,DE")
        row = live.row(f"{org} order")
        got[org] = (body["mapping"], row["factor_id"], row["suggested"], row["status"],
                    row["basis"], live.run(hdr)["total_co2e"])
    assert got["Holder"] == got["Without"] == (
        {"auto": 1, "needs_review": 0, "unmapped": 0}, ref, None, "auto", "exact",
        100 * 3.0), got
