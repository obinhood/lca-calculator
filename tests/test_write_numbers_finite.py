"""Every number these write routes store is finite and in range, or refused naming it.

FastAPI reads "inf" and "nan" as float query values, and `json.loads` reads NaN. They
were stored, and every later read of the row was a 500 (Starlette will not render one):
- POST /finance/positions checked four of its six numbers. investee_scope3_tco2e=inf was
  stored, and GET /finance/positions, /reports/pcaf and the run failed; -1000 was stored
  and the PCAF report showed a financed total of -450 tCO2e. investee_revenue_millions=inf
  made GET /finance/positions and the tenant export fail.
- POST /scope3/declarations checked the screening estimate and threshold only for a
  not_material category: an included category's inf estimate was stored, -1 and 101 were
  500s from the database's own CHECK constraints, and criteria_json {"size": NaN} was
  stored as written.
- POST /lca/assessments/{id}/items stored quantity=inf.
Each is now a 400 naming the field, through one shared rule (services/finite.py), and
nothing is stored. On PostgreSQL a NaN is stored as NaN; SQLite stores it as NULL.
"""
import math

import pytest

from app.services.ghgp import SEVEN_CRITERIA
from tests.finite_util import (  # noqa: F401  (fixtures)
    body, detail, factor, fenv, fenv_both, finite_migrated, period, stored)
from tests.postgres_util import postgres_engine, postgres_templates  # noqa: F401

POSITION = {"investee_name": "Investee", "asset_class": "listed_equity", "currency": "EUR",
            "outstanding_amount": 50, "attribution_denominator": 100,
            "investee_scope1_tco2e": 100}
JUSTIFIED = "we sell nothing that is processed downstream by a third party"
METHOD = {"method_description": "spend-based EEIO over the year's supplier invoices"}


def _position(e, **over):
    return e.c.post("/finance/positions", headers=e.hdr, params={**POSITION, **over})


@pytest.mark.parametrize("field,value", [
    ("investee_scope3_tco2e", "inf"), ("investee_scope3_tco2e", "-inf"),
    ("investee_scope3_tco2e", "nan"), ("investee_scope3_tco2e", -1000),
    ("investee_scope3_tco2e", -101), ("investee_revenue_millions", "inf"),
    ("investee_revenue_millions", "nan"), ("investee_revenue_millions", -1)])
def test_a_position_number_that_is_not_finite_or_is_negative_is_refused(fenv_both, field,
                                                                        value):
    r = _position(fenv_both, **{field: value})
    assert (r.status_code, detail(r)) == (400, f"{field} must be a finite number >= 0")
    assert stored(fenv_both, "select count(*) from financed_positions") == [(0,)]


def test_a_finite_scope3_and_revenue_are_stored_and_attributed(fenv):
    """The control: 50 outstanding over 100 attributes half the investee. Scope 1 100 t
    gives 50 t, Scope 3 40 t gives 20 t: a financed total of 70 tCO2e. Revenue 0 is a
    figure too (PAI 3 then has no intensity to compute)."""
    assert _position(fenv, investee_scope3_tco2e=40, investee_revenue_millions=0
                     ).status_code == 200
    pcaf = fenv.c.get("/reports/pcaf", headers=fenv.hdr)
    assert pcaf.status_code == 200, pcaf.text
    assert (body(pcaf) or {}).get("financed_emissions_tco2e") == {
        "scope1": 50.0, "scope2": 0.0, "scope3": 20.0, "total": 70.0}


def test_a_position_whose_financed_emissions_overflow_is_refused_at_the_write(fenv):
    """1.797693134862316e305 outstanding over 100, at 100 t of Scope 1, finances
    1.797693134862316e305 t, which a run holds in kg: 1.797693134862316e308 kg is past the
    largest float, and every run with financed emissions was refused, with no route to
    correct or remove the position. The control: 1e302 finances 1e302 t, 1e305 kg."""
    big = 1.797693134862316e305
    assert math.isinf(big / 100 * 100 * 1000.0) and math.isfinite(1e302 / 100 * 100 * 1000.0)
    r = _position(fenv, outstanding_amount=big)
    assert r.status_code == 400, r.text
    assert detail(r).startswith("the financed emissions this position attributes are not "
                                "a finite number of kgCO2e"), r.text
    assert stored(fenv, "select count(*) from financed_positions") == [(0,)]
    assert _position(fenv, outstanding_amount=1e302).status_code == 200
    assert stored(fenv, "select outstanding_amount from financed_positions") == [(1e302,)]


def _declare(e, pid, status, *, criteria=None, **numbers):
    evidence = {"included": METHOD}.get(status, {"justification": JUSTIFIED})
    params = {"reporting_period_id": pid, "category": 1, "status": status, **numbers}
    if status == "not_material":
        params.setdefault("screening_estimate_tco2e", 5)
        params.setdefault("materiality_threshold_pct", 1)
        criteria = criteria or '{%s}' % ", ".join(f'"{k}": "low"' for k in SEVEN_CRITERIA)
    if criteria is not None:
        params["criteria_json"] = criteria
    return e.c.post("/scope3/declarations", headers=e.hdr, params=params, json=evidence)


STATUSES = ("included", "not_applicable", "not_material", "not_measured")


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("field,value", [
    ("screening_estimate_tco2e", "inf"), ("screening_estimate_tco2e", "nan"),
    ("screening_estimate_tco2e", -1), ("materiality_threshold_pct", 101),
    ("materiality_threshold_pct", "inf"), ("materiality_threshold_pct", -1)])
def test_a_screening_number_out_of_range_is_refused_for_every_status(fenv_both, status,
                                                                     field, value):
    pid = period(fenv_both)
    r = _declare(fenv_both, pid, status, **{field: value})
    assert (r.status_code, field in detail(r)) == (400, True), r.text
    assert stored(fenv_both, "select count(*) from scope3_category_declarations") == [(0,)]


@pytest.mark.parametrize("status", STATUSES)
def test_the_screening_numbers_in_range_are_stored_for_every_status(fenv, status):
    """The control: 0 t and 0..99 % are screens the database's constraints accept."""
    pid = period(fenv)
    r = _declare(fenv, pid, status, screening_estimate_tco2e=0, materiality_threshold_pct=99)
    assert r.status_code == 200, r.text
    assert stored(fenv, "select screening_estimate_tco2e, materiality_threshold_pct from "
                        "scope3_category_declarations") == [(0.0, 99.0)]


@pytest.mark.parametrize("status", ("included", "not_material"))
@pytest.mark.parametrize("token", ("NaN", "Infinity", "-Infinity", "1e400"))
def test_criteria_json_holding_a_number_json_cannot_carry_is_refused(fenv, status, token):
    pid = period(fenv)
    crit = '{%s}' % ", ".join(f'"{k}": {token if k == "size" else chr(34) + "low" + chr(34)}'
                              for k in SEVEN_CRITERIA)
    r = _declare(fenv, pid, status, criteria=crit)
    assert (r.status_code, detail(r).startswith("criteria_json must be valid JSON")) == (
        400, True), r.text
    assert token.lstrip("-") in detail(r), r.text
    assert stored(fenv, "select count(*) from scope3_category_declarations") == [(0,)]
    # The control: the same criteria with a finite number are stored as given.
    ok = _declare(fenv, pid, status, criteria=crit.replace(token, "5"))
    assert ok.status_code == 200, ok.text
    assert '"size": 5' in stored(fenv, "select criteria from scope3_category_declarations"
                                 )[0][0]


def _assessment(e):
    r = e.c.post("/lca/assessments", headers=e.hdr, params={
        "name": "Widget", "standard": "en_15804", "functional_unit": "1 kg"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _item(e, aid, fid, quantity, stage="A1-A3"):
    return e.c.post(f"/lca/assessments/{aid}/items", headers=e.hdr, params={
        "stage": stage, "quantity": quantity, "unit": "kWh", "factor_id": fid})


@pytest.mark.parametrize("quantity", ("inf", "-inf", "nan"))
def test_an_lca_item_quantity_that_is_not_finite_is_refused(fenv_both, quantity):
    fid = factor(fenv_both, category="electricity", unit="kWh", value=0.5)
    r = _item(fenv_both, _assessment(fenv_both), fid, quantity)
    assert (r.status_code, detail(r)) == (400, "quantity must be a finite number")
    assert stored(fenv_both, "select count(*) from lca_items") == [(0,)]


def test_a_negative_lca_quantity_is_still_a_module_d_recovery(fenv):
    """The control, and why the bound is finiteness only: Module D credits recovery as a
    negative quantity (tests/test_lca_sector.py). 2 kWh at 0.5 is 1 kg in A1-A3, and
    -30 kWh is -15 kg in D."""
    fid = factor(fenv, category="electricity", unit="kWh", value=0.5)
    aid = _assessment(fenv)
    assert _item(fenv, aid, fid, 2).status_code == 200
    assert _item(fenv, aid, fid, -30, stage="D").status_code == 200
    assert sorted(stored(fenv, "select stage, quantity from lca_items")) == [
        ("A1-A3", 2.0), ("D", -30.0)]


# --- POST /bills/validate: a number JSON cannot carry is refused, never reconciled ------

BILL = {"registers": [{"register_id": "R1", "consumption": 6000.0, "unit": "kWh",
                       "read_quality": 0},
                      {"register_id": "R2", "consumption": 4000.0, "unit": "kWh",
                       "read_quality": 8}],
        "total_consumption": 10000.0, "unit_rate": 0.25, "standing_charge": 0.5,
        "days": 31, "subtotal": 2515.5, "vat": 100.0, "total": 2615.5,
        "period_start": "2027-01-01", "period_end": "2027-01-31"}


def _bill(e, field=None, token=None):
    """BILL as JSON, with `field` (or the first register's consumption, "R1") written as
    the raw token: json.dumps cannot write NaN or 1e400 the way a client can."""
    import json
    b = json.loads(json.dumps(BILL))
    if field == "R1":
        b["registers"][0]["consumption"] = "__X__"
    elif field:
        b[field] = "__X__"
    raw = json.dumps(b).replace('"__X__"', token or "0").encode()
    return e.c.post("/bills/validate", headers={**e.hdr, "Content-Type": "application/json"},
                    content=raw)


@pytest.mark.parametrize("field,token", [
    ("R1", "Infinity"), ("R1", "NaN"), ("total_consumption", "NaN"),
    ("subtotal", "NaN"), ("vat", "-Infinity"), ("days", "NaN"), ("total", "1e400")])
def test_a_bill_holding_a_number_json_cannot_carry_is_refused_not_reconciled(fenv, field,
                                                                             token):
    """Infinity in a register reconciled true over a figure shown as null; NaN in a total
    reconciled true too, its checks not_assessable and nothing failed. RFC 8259 numbers
    are finite, so the body is refused whole, as it names."""
    r = _bill(fenv, field, token)
    assert r.status_code == 400, r.text
    assert detail(r).startswith("body must be a JSON object of finite numbers: "), r.text
    assert token.lstrip("-") in detail(r), r.text


def test_a_bill_with_finite_numbers_reconciles_as_before(fenv):
    """The control: 6000 + 4000 = 10000 kWh; 10000 x 0.25 + 0.5 x 31 = 2515.5;
    2515.5 + 100 = 2615.5; 1..31 January is 31 days. Every check passes."""
    r = _bill(fenv)
    assert r.status_code == 200, r.text
    rec = r.json()["reconciliation"]
    assert (rec["reconciles"], rec["trustworthy"], rec["failed"]) == (True, True, 0)
    assert {c["check"]: c["result"] for c in rec["checks"]} == {
        "registers_sum_to_total": "pass", "line_items_sum_to_subtotal": "pass",
        "subtotal_plus_vat_equals_total": "pass", "period_length_matches_day_count": "pass"}


# --- a write whose result holds a figure that is not finite is not a success ------------

def _footprint(n, pcf_excl):
    """A conforming PACT v3 ProductFootprint (tests/test_pact.py's), 10 kg declared."""
    import json
    return json.dumps({
        "id": f"{n:08d}-da16-4dc1-9185-11d97476c254", "specVersion": "3.0.3",
        "created": "2027-02-01T10:00:00Z", "status": "Active",
        "companyName": "Acme Chemicals GmbH",
        "companyIds": ["urn:pact:company:customcode:buyer-assigned:acme"],
        "productDescription": "Polypropylene homopolymer",
        "productIds": [f"urn:pact:product:customcode:buyer-assigned:PP-{n}"],
        "productNameCompany": "AcmePP",
        "pcf": {"declaredUnitOfMeasurement": "kilogram", "declaredUnitAmount": "10",
                "productMassPerDeclaredUnit": "10",
                "referencePeriodStart": "2026-01-01T00:00:00Z",
                "referencePeriodEnd": "2027-01-01T00:00:00Z",
                "pcfExcludingBiogenicUptake": pcf_excl, "pcfIncludingBiogenicUptake": "40.5",
                "fossilCarbonContent": "8.5", "fossilGhgEmissions": "41.2",
                "packagingEmissionsIncluded": False, "exemptedEmissionsPercent": "1.5",
                "ipccCharacterizationFactors": ["AR6"],
                "crossSectoralStandards": ["ISO14067"], "primaryDataShare": "62.5",
                "geographyCountry": "DE",
                "dqi": {"technologicalDQR": "2.0", "geographicalDQR": "1.5",
                        "temporalDQR": "2.5"}}}).encode()


def _import(e, doc):
    return e.c.post("/pact/footprints/import", content=doc,
                    headers={**e.hdr, "Content-Type": "application/json"})


def test_an_import_whose_figure_is_not_finite_is_not_reported_stored(fenv):
    """The decimal string "1e400" is float inf. The import answered 500 with the row
    stored; the response net then served it as 200 'stored: true' with the figure null.
    However the import is refused, it is never reported as a success."""
    r = _import(fenv, _footprint(2, "1e400"))
    assert r.status_code >= 400, r.text
    assert (body(r) or {}).get("stored") is not True, r.text


def test_an_import_whose_figure_is_finite_is_stored(fenv):
    """The control: 42.0 kg over the declared 10 kg is 4.2 kgCO2e per kg."""
    r = _import(fenv, _footprint(1, "42.0"))
    assert r.status_code == 200, r.text
    assert (r.json()["stored"], r.json()["kg_co2e_per_unit"]) == (True, 4.2)


def test_the_response_net_serves_a_read_and_refuses_a_success_over_inf():
    """The mechanism the app uses for every body (default_response_class): a READ (GET)
    holding inf is served with it null and why; any other method's 2xx is refused, as
    no figure that is not finite can be reported as a write's or a check's result; a
    refusal that already says why keeps its status."""
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from app.services.finite import JSONResponse
    probe = FastAPI(default_response_class=JSONResponse)

    @probe.get("/thing")
    @probe.post("/thing")
    def thing():
        return {"stored": True, "figure": float("inf"), "other": 2.0}

    @probe.post("/refused")
    def refused():
        return JSONResponse({"detail": "no", "figure": float("nan")}, status_code=409)

    c = TestClient(probe)
    read = c.get("/thing")
    assert read.status_code == 200
    assert (read.json()["figure"], read.json()["other"]) == (None, 2.0)
    assert read.json()["non_finite_figures"]["paths"] == ["figure"]
    wrote = c.post("/thing")
    assert wrote.status_code == 422, wrote.text
    said = wrote.json()
    assert "stored" not in said and said["error"]["context"]["non_finite_figures"][
        "paths"] == ["figure"]
    assert said["detail"].startswith("not a success: the result of this POST holds 1 "
                                     "figure(s) that are not finite numbers"), said
    kept = c.post("/refused")
    assert (kept.status_code, kept.json()["figure"]) == (409, None)
