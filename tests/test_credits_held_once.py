"""A carbon credit is one credit however its registry and serial are typed, and a removal
recorded as sold is not counted again in the inventory.

`carbon_credits` was unique on the RAW (registry, serial_number), so ('puro', S),
('Puro', S) and ('puro', S + ' ') were three credits: each registered, held and retired,
by one organisation or by two, and neutrality counted the one tonne three times (1.83 t
gross against 3.0 t applied: neutral, and an ISO 14068-conformant claim). The removals
gate's double-claim check (R4) compared the same raw pair, so a removal carrying the
serial of a credit the organisation holds, typed in another case, read as ready; and a
removal recorded as SOLD (a credit serial) with `attribute_retained` left at its default
was counted as if it were kept. A credit with no serial, sent twice, was two credits.

Every request goes through the real routes over a migrated database
(tests/credit_register_util.py). The inventory is 10,000 kWh of GB gas at the catalogue's
0.18316 kgCO2e/kWh: 1,831.6 kg, 1.8316 tCO2e.
"""
import pytest

from tests.credit_register_util import (  # noqa: F401  (api and its template are fixtures)
    GAS_KG_PER_KWH, api, credit, inventory, message, org, register_template, removal, report,
    retire, run)

SERIAL = "PURO-2025-000001"
GROSS_T = 10000 * GAS_KG_PER_KWH / 1000              # 1.8316 tCO2e


def _post_credit(api, hdr, **params):
    p = {"registry": "puro", "quantity_tco2e": 1.0, "credit_type": "removal",
         "vintage_year": 2025, **params}
    return api.c.post("/credits", headers=hdr, params=p)


def _credits(api, hdr):
    return api.c.get("/credits", headers=hdr).json()["items"]


# --- one serial, one credit -------------------------------------------------------------

def test_one_registry_serial_is_one_credit_however_it_is_typed(api):
    a, b = org(api, "Alpha"), org(api, "Bravo")
    first = credit(api, a, registry="puro", serial_number=SERIAL)
    for hdr, registry, serial in ((a, "Puro", SERIAL), (a, " PURO ", SERIAL.lower() + " "),
                                  (b, "PURO", SERIAL), (b, "puro", "\tpuro-2025-000001")):
        r = _post_credit(api, hdr, registry=registry, serial_number=serial)
        assert r.status_code == 409, (registry, serial, r.status_code, r.text[:200])
        # The organisation that holds it is told which of its credits it is; another one
        # learns only that the serial is taken, never whose record holds it.
        named = f"credit id {first['id']}" in message(r)
        assert named is (hdr is a), message(r)
    assert [c["id"] for c in _credits(api, a)] == [first["id"]]
    assert _credits(api, b) == []
    # The control: another serial is another credit.
    credit(api, a, registry="puro", serial_number="PURO-2025-000002")
    assert len(_credits(api, a)) == 2


def test_an_invisible_character_or_a_run_of_spaces_makes_no_other_credit(api):
    """A zero-width space, a soft hyphen, a byte-order mark or a word joiner (Unicode format
    characters, category Cf) draws nothing, and the SPA's HTML draws a run of spaces or a
    tab as one space: each pair below looks like one serial, and each was registered and
    retirable as a second credit beside the first."""
    a, b = org(api, "Alpha"), org(api, "Bravo")
    first = credit(api, a, registry="puro", serial_number=SERIAL)
    spaced = credit(api, a, registry="verra", serial_number="VCS 77-1")
    for hdr, registry, serial in (
            (a, "puro", SERIAL + "\u200b"), (a, "pu\u00adro", SERIAL),
            (b, "\ufeffpuro", SERIAL), (b, "puro", "PURO-2025-\u2060000001"),
            (a, "verra", "VCS  77-1"), (b, "verra", "VCS\t77-1"), (a, "ver ra", "VCS 77-1")):
        r = _post_credit(api, hdr, registry=registry, serial_number=serial)
        if (registry, serial) == ("ver ra", "VCS 77-1"):
            # The control: a space where there was none is another registry.
            assert r.status_code == 200, r.text[:200]
            continue
        assert r.status_code == 409, (registry, serial, r.status_code, r.text[:200])
    assert sorted(c["id"] for c in _credits(api, a))[:2] == [first["id"], spaced["id"]]
    assert len(_credits(api, a)) == 3 and _credits(api, b) == []


def test_the_serial_is_stored_as_entered_less_its_surrounding_whitespace(api):
    a = org(api, "Alpha")
    made = credit(api, a, registry="  Puro ", serial_number="\t" + SERIAL + "  ")
    row = next(c for c in _credits(api, a) if c["id"] == made["id"])
    assert (row["registry"], row["serial_number"]) == ("Puro", SERIAL)
    assert (row.get("registry_key"), row.get("serial_key")) == ("puro", SERIAL.lower())
    # A blank serial is no serial (the credit is then identified by its fields), and a
    # blank registry names no registry at all.
    blank = credit(api, a, serial_number="   ", project_id="P-1")
    assert next(c for c in _credits(api, a) if c["id"] == blank["id"])["serial_number"] is None
    unseen = credit(api, a, serial_number=" \u200b ", project_id="P-2")    # draws nothing
    assert next(c for c in _credits(api, a)
                if c["id"] == unseen["id"])["serial_number"] is None
    r = _post_credit(api, a, registry="   ", serial_number="X-1")
    assert r.status_code == 400 and "registry" in message(r), r.text[:200]


def test_the_neutrality_statement_names_the_serial_of_each_credit_it_counts(api):
    a = org(api, "Alpha")
    period = inventory(api, a)
    run_id = run(api, a, period)
    held = credit(api, a, registry="puro", serial_number=SERIAL)
    retire(api, a, held["id"], run_id)
    n = report(api, a, "neutrality", run_id=run_id)
    assert [(c["id"], c.get("serial_number")) for c in n["credits"]] == [(held["id"], SERIAL)]
    assert n["credits_applied_tco2e"] == 1.0
    assert n["residual_tco2e"] == pytest.approx(GROSS_T - 1.0)      # 0.83 t uncovered
    assert n["neutral"] is False


# --- a credit with no serial, sent twice --------------------------------------------------

def test_a_credit_with_no_serial_sent_twice_is_registered_once(api):
    a, b = org(api, "Alpha"), org(api, "Bravo")
    fields = {"registry": "gold_standard", "project_id": "GS-1234", "quantity_tco2e": 0.5,
              "credit_type": "removal", "vintage_year": 2024, "ccp_approved": True}
    first = credit(api, a, **fields)
    again = _post_credit(api, a, **{**fields, "registry": "Gold_Standard ",
                                    "project_id": "gs-1234"})
    assert again.status_code == 409, again.text[:200]
    # It names the credit already recorded, and the field that tells two credits apart.
    assert f"credit id {first['id']}" in message(again)
    assert "serial_number" in message(again)
    # Any field that differs makes another credit, and another organisation's is its own.
    credit(api, a, **{**fields, "quantity_tco2e": 0.25})
    credit(api, a, **{**fields, "vintage_year": 2023})
    credit(api, a, **{**fields, "serial_number": "GS-1-2-3"})
    credit(api, b, **fields)
    assert len(_credits(api, a)) == 4 and len(_credits(api, b)) == 1


# --- the removals gate: a tonne sold is not also counted --------------------------------

@pytest.mark.parametrize("registry,serial", [
    ("PURO", SERIAL.lower()), (" puro ", " " + SERIAL), (None, SERIAL),
    ("pu\u00adro", SERIAL + "\u200b")])
def test_a_removal_carrying_the_serial_of_a_credit_this_org_holds_is_a_double_claim(
        api, registry, serial):
    a = org(api, "Alpha")
    period = inventory(api, a)
    held = credit(api, a, registry="puro", serial_number=SERIAL)
    removal(api, a, reporting_period_id=period, credit_serial_if_sold=serial,
            **({"credit_registry": registry} if registry is not None else {}))
    blockers = report(api, a, "removals", run_id=run(api, a, period))["blockers"]
    assert any("both an inventory removal and a credit" in b
               and f"credit id {held['id']}" in b for b in blockers), blockers
    # A credit voided as entered by mistake is held by no one: what is left is the sale the
    # removal records.
    r = api.c.post(f"/credits/{held['id']}/void", headers=a,
                   json={"reason": "typed from the buyer's retirement notice"})
    assert r.status_code == 200, r.text[:200]
    blockers = report(api, a, "removals", run_id=run(api, a, period))["blockers"]
    assert not any("both an inventory removal and a credit" in b for b in blockers), blockers
    assert any("sold under" in b for b in blockers), blockers


def test_a_removal_recorded_as_sold_is_a_double_claim_whatever_attribute_retained_says(api):
    """`attribute_retained` defaults to true, so a stored true says nothing; a credit serial
    the removal was sold under says it was sold, and the statement is blocked as for
    attribute_retained=false."""
    sold, kept = org(api, "Sold"), org(api, "Kept")
    sold_p, kept_p = inventory(api, sold), inventory(api, kept)
    removal(api, sold, reporting_period_id=sold_p, credit_registry="isometric",
            credit_serial_if_sold="ISO-0042")
    # The control: a blank serial records no sale, so the removal is counted.
    removal(api, kept, reporting_period_id=kept_p, credit_registry="isometric",
            credit_serial_if_sold="   ")
    rep = report(api, sold, "removals", run_id=run(api, sold, sold_p))
    assert rep["disclosure_ready"] is False
    assert any("ISO-0042" in b and "sold" in b for b in rep["blockers"]), rep["blockers"]
    control = report(api, kept, "removals", run_id=run(api, kept, kept_p))
    assert control["blockers"] == [] and control["disclosure_ready"] is True
    assert control["inventory_removals_kg"] == 5000.0              # 5.0 t, counted once
