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
    assert run["method_split"]["primary_data_share_pct"] == 100.0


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
