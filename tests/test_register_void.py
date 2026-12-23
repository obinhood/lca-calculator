"""A removal or a credit entered by mistake is voided, saying why, instead of living forever;
and one sent twice is recorded once.

The removals ledger and the credits register had a POST and a GET and nothing else: no
DELETE, PATCH or PUT, so a record entered twice, or wrongly, counted in every statement
from then on. A replayed POST /removals doubled the inventory's removals (10,000 kg for
one 5 t removal) and the statement stayed ready.

`POST /removals/{id}/void` and `POST /credits/{id}/void` keep the row, stamped with who
voided it, when and why (a REQUIRED `reason` in the JSON body). A voided removal leaves
the inventory: a run that froze it no longer matches the ledger (R5) until recomputed.
A voided credit counts toward no claim and holds no serial; a RETIRED credit stays
retired, because a retirement at the registry is not undone by correcting our record of
it: what moves is `applied_to_run_id`, kept as `voided_applied_to_run_id`.
"""
import pytest

from tests.credit_register_util import (  # noqa: F401  (api and its template are fixtures)
    api, credit, inventory, message, org, register_template, removal, report, retire, run,
    sql)

WHY = "entered twice by mistake: the second copy of the March delivery"
SERIAL = "PURO-2025-000001"


def _void(api, hdr, kind, record_id, reason=WHY, expect=200):
    r = api.c.post(f"/{kind}/{record_id}/void", headers=hdr,
                   json=None if reason is None else {"reason": reason})
    assert r.status_code == expect, r.text[:300]
    return r.json()


def _items(api, hdr, path):
    return {i["id"]: i for i in api.c.get(path, headers=hdr).json()["items"]}


# --- a removal sent twice -------------------------------------------------------------------

def test_a_removal_sent_twice_is_recorded_once(api):
    a = org(api, "Alpha")
    period = inventory(api, a)
    first = removal(api, a, reporting_period_id=period)
    # The same removal: its codes in another case, its prose reworded.
    again = api.c.post("/removals", headers=a, params={
        "removal_category": "technological", "method": " DAC", "scope": "1",
        "quantity_tco2e": 5, "quantification_method": "metered",
        "monitoring_method": "flow metering at the well", "expected_durability_years": 10000,
        "as_of_date": "2025-12-31", "reporting_period_id": period})
    assert again.status_code == 409, again.text[:300]
    assert f"removal record {first['id']}" in message(again)
    assert f"POST /removals/{first['id']}/void" in message(again)      # the remedy
    assert list(_items(api, a, "/removals")) == [first["id"]]
    rep = report(api, a, "removals", run_id=run(api, a, period))
    assert rep["inventory_removals_kg"] == 5000.0                     # 5.0 t once, x 1000
    # The control: a removal that differs in any number is another removal.
    removal(api, a, reporting_period_id=period, quantity_tco2e=2.5)


def test_a_copy_stored_before_replays_were_refused_is_warned_of_until_voided(api):
    """The migration cannot tell a copy from a second real removal of the same size, so it
    leaves both counted, the later one with no submission hash: every run says so."""
    a = org(api, "Alpha")
    period = inventory(api, a)
    first = removal(api, a, reporting_period_id=period)
    columns = ("organisation_id, entity_id, reporting_period_id, record_kind, "
               "reverses_record_id, removal_category, method, scope, quantity_tco2e, "
               "quantification_method, storage_medium, expected_durability_years, "
               "monitoring_method, monitoring_period_years, reversal_accounting, "
               "attribute_retained, credit_registry, credit_serial_if_sold, uncertainty_pct, "
               "buffer_pct, vintage_year, as_of_date, created_at")
    sql(api, f"INSERT INTO removal_records ({columns}) SELECT {columns} FROM removal_records "
             f"WHERE id = ?", (first["id"],))
    copy = sql(api, "SELECT max(id) FROM removal_records")[0][0]
    rep = report(api, a, "removals", run_id=run(api, a, period))
    assert rep["inventory_removals_kg"] == 10000.0                  # 5.0 t twice, x 1000
    said = [w for w in rep["warnings"] if f"removal records {first['id']}, {copy} " in w]
    assert said and f"POST /removals/{copy}/void" in said[0], rep["warnings"]
    _void(api, a, "removals", copy)
    after = report(api, a, "removals", run_id=run(api, a, period))
    assert after["inventory_removals_kg"] == 5000.0
    assert not any("repeat one submission" in w for w in after["warnings"]), after["warnings"]


# --- voiding a removal -------------------------------------------------------------------------

def test_a_voided_removal_leaves_the_inventory_and_a_run_that_froze_it_must_recompute(api):
    a = org(api, "Alpha")
    period = inventory(api, a)
    wrong = removal(api, a, reporting_period_id=period)                    # 5.0 t
    right = removal(api, a, reporting_period_id=period, quantity_tco2e=3.0)
    filed = run(api, a, period)
    before = report(api, a, "removals", run_id=filed)
    assert (before["inventory_removals_kg"], before["blockers"]) == (8000.0, [])
    out = _void(api, a, "removals", wrong["id"])
    assert out["voided"] is True and out["runs_that_froze_it"] == [filed]
    assert (out["removal"]["void_reason"], out["removal"]["voided_actor"]) == (WHY, "org_key")
    stale = report(api, a, "removals", run_id=filed)
    assert any("changed since this run froze it" in b for b in stale["blockers"])
    after = report(api, a, "removals", run_id=run(api, a, period))
    assert (after["inventory_removals_kg"], after["blockers"]) == (3000.0, [])
    # Nothing is deleted: the voided row is listed, saying who voided it, when and why.
    rows = _items(api, a, "/removals")
    assert set(rows) == {wrong["id"], right["id"]}
    assert rows[wrong["id"]]["voided_at"] and rows[wrong["id"]]["void_reason"] == WHY
    assert rows[right["id"]]["voided_at"] is None
    # A voided removal holds no submission: the right one can be recorded again.
    removal(api, a, reporting_period_id=period)


def test_a_void_says_why_in_the_body_and_is_final(api):
    a = org(api, "Alpha")
    rec = removal(api, a)
    url = f"/removals/{rec['id']}/void"
    for kw, status, says in (
            ({}, 400, "reason is required"),
            ({"json": {}}, 400, "reason is required"),
            ({"json": {"reason": " \n "}}, 400, "reason is required"),
            ({"json": {"reason": "x" * 2001}}, 400, "at most 2000"),
            ({"json": {"reason": WHY}, "params": {"reason": WHY}}, 400, "request body"),
            ({"json": {"reason": WHY, "why": WHY}}, 422, "")):
        r = api.c.post(url, headers=a, **kw)
        assert r.status_code == status and says in r.text, (kw, r.status_code, r.text[:300])
    assert _items(api, a, "/removals")[rec["id"]]["voided_at"] is None    # nothing voided
    _void(api, a, "removals", rec["id"])
    again = api.c.post(url, headers=a, json={"reason": "and again"})
    assert again.status_code == 409 and "final" in message(again), again.text[:300]
    assert _items(api, a, "/removals")[rec["id"]]["void_reason"] == WHY


def test_only_a_credential_that_may_write_voids_and_only_its_own_records(api):
    a, b = org(api, "Alpha"), org(api, "Bravo")
    rec, held = removal(api, a), credit(api, a, serial_number=SERIAL)
    reader = api.c.post("/tokens", headers=a, params={"scopes": "read"},
                        json={"label": "auditor"}).json()["api_key"]
    for kind, rid in (("removals", rec["id"]), ("credits", held["id"])):
        for hdr, status in (({}, 401), ({"X-API-Key": "nope"}, 401),
                            ({"X-API-Key": reader}, 403)):
            _void(api, hdr, kind, rid, expect=status)
        foreign = _void(api, b, kind, rid, expect=404)
        assert foreign == _void(api, b, kind, 10 ** 9, expect=404)    # as if it were nowhere
        assert _void(api, b, kind, 2 ** 63, expect=404) == foreign    # past the widest key
    assert _items(api, a, "/removals")[rec["id"]]["voided_at"] is None
    assert _items(api, a, "/credits")[held["id"]]["voided_at"] is None


def test_a_removal_a_live_reversal_names_is_voided_only_after_the_reversal(api):
    a = org(api, "Alpha")
    period = inventory(api, a)
    rec = removal(api, a, reporting_period_id=period)
    rev = removal(api, a, reporting_period_id=period, record_kind="reversal",
                  reverses_record_id=rec["id"], quantity_tco2e=1.0)
    r = api.c.post(f"/removals/{rec['id']}/void", headers=a, json={"reason": WHY})
    assert r.status_code == 409 and f"POST /removals/{rev['id']}/void" in message(r), r.text
    _void(api, a, "removals", rev["id"])
    _void(api, a, "removals", rec["id"])
    # And no new reversal may name a voided removal.
    r = api.c.post("/removals", headers=a, params={
        "removal_category": "technological", "method": "dac", "scope": "1",
        "quantity_tco2e": 0.5, "quantification_method": "metered", "record_kind": "reversal",
        "reverses_record_id": rec["id"], "reporting_period_id": period})
    assert r.status_code == 409 and "voided" in message(r), r.text[:300]


# --- voiding a credit ------------------------------------------------------------------------

def test_a_voided_credit_counts_toward_no_claim_stays_retired_and_frees_its_serial(api):
    a, b = org(api, "Alpha"), org(api, "Bravo")
    period = inventory(api, a)
    filed = run(api, a, period)
    typo = credit(api, a, registry="puro", serial_number=SERIAL)        # Bravo's credit
    retire(api, a, typo["id"], filed)
    assert report(api, a, "neutrality", run_id=filed)["credits_applied_tco2e"] == 1.0
    out = _void(api, a, "credits", typo["id"])["credit"]
    # A retirement is not undone: the record of it moves off the run it was applied to.
    assert out["retired"] is True and out["retirement_date"]
    assert (out["applied_to_run_id"], out["voided_applied_to_run_id"]) == (None, filed)
    n = report(api, a, "neutrality", run_id=filed)
    assert (n["credits_applied_tco2e"], n["credits"]) == (0.0, [])
    # Its serial is free, so the credit's true holder registers it.
    credit(api, b, registry="PURO", serial_number=SERIAL)
    # A voided entry is never retired again, nor voided twice.
    r = api.c.post(f"/credits/{typo['id']}/retire", headers=a, params={"run_id": filed})
    assert r.status_code == 409 and "voided" in message(r), r.text[:300]
    _void(api, a, "credits", typo["id"], expect=409)
    assert _items(api, a, "/credits")[typo["id"]]["void_reason"] == WHY
    # Nor is one voided before it was ever retired.
    spare = credit(api, a, serial_number="PURO-2025-000009")
    _void(api, a, "credits", spare["id"])
    r = api.c.post(f"/credits/{spare['id']}/retire", headers=a, params={"run_id": filed})
    assert r.status_code == 409 and "voided" in message(r), r.text[:300]
    assert _items(api, a, "/credits")[spare["id"]]["retired"] is False


def test_a_voided_credit_is_not_an_unretired_credit_in_the_register(api):
    """Neutrality's register hygiene counts the credits held and not yet retired. A voided
    entry is held by no one (its serial is free for its true holder), so it is not one."""
    a = org(api, "Alpha")
    filed = run(api, a, inventory(api, a))
    mistake = credit(api, a, project_id="GS-1")                     # no serial, never retired
    held = credit(api, a, serial_number=SERIAL)

    def unretired():
        return report(api, a, "neutrality", run_id=filed)["unretired_credits_in_register"]
    assert unretired() == 2
    _void(api, a, "credits", mistake["id"])
    assert unretired() == 1                                         # `held`, and only it
    retire(api, a, held["id"], filed)
    assert unretired() == 0


@pytest.mark.parametrize("kind", ["credits", "removals"])
def test_a_voided_record_is_listed_with_who_voided_it(api, kind):
    a = org(api, "Alpha")
    made = credit(api, a, serial_number=SERIAL) if kind == "credits" else removal(api, a)
    member = api.c.post("/users", headers=a, json={"email": "preparer@alpha.test"}).json()
    key = api.c.post("/tokens", headers=a, params={"scopes": "write", "user_id": member["id"]},
                     json={"label": "preparer"}).json()["api_key"]
    _void(api, {"X-API-Key": key}, kind, made["id"])
    row = _items(api, a, f"/{kind}")[made["id"]]
    assert (row["voided_actor"], row["voided_actor_user_id"]) == (
        "user:preparer@alpha.test", member["id"])
