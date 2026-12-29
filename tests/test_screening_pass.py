"""A screen is recorded as a pass, and a run's statement says what it was judged against.

UNC-08: the materiality the preparer screened at is the one the register and the run's
frozen statement use. UNC-09: a run never screened, or computed after its data changed,
says so, where it used to freeze the statement of a clean screen. Driven through the real
routes over the real migration (tests/screening_env.py), with electricity at 0.2 kg/kWh.
"""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.models import ActivityRecord
from app.services import calc, screening, screening_pass
from app.services.screening import SCREENING_VERSION
from tests.screening_env import (  # noqa: F401  (fixtures)
    ELEC, HEAD, activity_ids, alembic, client, dispose, findings, migrated, org, org_factor,
    rebind, run, screen, statement, upload,
)

SITE_AND_COPIES = [("2025-01-15", "electricity", "Site", 8000),
                   ("2025-02-15", "electricity", "Feb invoice", 100),
                   ("2025-02-15", "electricity", "Feb invoice", 100)]


# --- UNC-08: the screen's thresholds are the register's and the run's -----------------

@pytest.mark.parametrize("pct,floor,exceeds", [(1.0, 0.1, True), (5.0, 0.25, False)])
def test_the_preparers_materiality_reaches_the_register_and_the_run(client, migrated,
                                                                    pct, floor, exceeds):
    """(8000 + 2 x 100) kWh x 0.2 = 1640 kg of inventory; the extra copy is 100 x 0.2 =
    20 kg. Screened at 1%, materiality is 16.4 kg and 20 kg exceeds it; at 5% (the
    control, which varies only the threshold screened at) it is 82 kg and does not."""
    hdr, _ = org(client, f"U8 screened at {pct}")
    upload(client, hdr, SITE_AND_COPIES)
    materiality = 1640 * pct / 100
    out = screen(client, hdr, materiality_pct=pct, trivial_floor_pct=floor)
    for led in (out["misstatement_ledger"], findings(client, hdr)[0]["misstatement_ledger"]):
        assert (led["materiality_pct"], led["trivial_floor_pct"]) == (pct, floor)
        assert led["materiality_kg"] == pytest.approx(materiality)
        assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(100 * ELEC)
        assert led["exceeds_materiality"] is exceeds

    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(8200 * ELEC)
    st = statement(client, hdr, res["run"]["id"])
    assert st["statement"]["materiality_pct"] == pct
    assert st["statement"]["materiality_kg"] == pytest.approx(materiality)
    assert st["statement"]["exceeds_materiality"] is exceeds
    blocker = (f"misstatement of 20.0 kgCO2e exceeds the {pct}% materiality threshold "
               f"({materiality:.1f} kgCO2e)")
    assert any(blocker in b for b in st["blockers"]) is exceeds, st["blockers"]
    assert st["statement"].get("trivial_floor_pct") == floor


def test_the_latest_screen_sets_the_thresholds(client, migrated):
    """Screened at 1%, then at 2% (neither the 5% default): the register reads 2%, so
    1640 x 0.02 = 32.8 kg, which the 20 kg copy does not exceed, and the run agrees."""
    hdr, _ = org(client, "U8 rescreened")
    upload(client, hdr, SITE_AND_COPIES)
    screen(client, hdr, materiality_pct=1.0, trivial_floor_pct=0.1)
    screen(client, hdr, materiality_pct=2.0, trivial_floor_pct=0.2)
    led = findings(client, hdr)[0]["misstatement_ledger"]
    assert (led["materiality_pct"], led["trivial_floor_pct"]) == (2.0, 0.2)
    assert led["materiality_kg"] == pytest.approx(32.8)
    assert led["exceeds_materiality"] is False
    st = statement(client, hdr, run(client, hdr)["run"]["id"])["statement"]
    assert (st["materiality_pct"], st["materiality_kg"]) == (2.0, pytest.approx(32.8))
    assert st.get("trivial_floor_pct") == 0.2


# --- an effect not wholly quantified: its known part counts, and the rest is unknown --

def _copies_one_unbound(c, migrated, name, plant_kwh):
    """HQ's 1000 kWh invoice three times and a plant, in FR, which no factor covers: each
    row waits for review on the GB factor's suggestion. The plant and two copies are
    approved onto it (0.2 kg/kWh), the third copy left with no factor."""
    hdr, oid = org(c, name)
    rows = [("HQ invoice", 1000)] * 3 + [("Plant", plant_kwh)]
    body = "".join(f"2025-01-15,electricity,,{d},{q},kWh,FR,,\n" for d, q in rows)
    r = c.post("/activities/upload_csv", headers=hdr,
               files={"file": ("fr.csv", (HEAD + body).encode(), "text/csv")})
    assert r.status_code == 200 and r.json()["mapping"]["needs_review"] == 4, r.text
    first, second, third, plant = activity_ids(migrated, oid)
    for aid in (first, second, plant):
        assert c.post(f"/mappings/{aid}/approve", headers=hdr).status_code == 200
    return hdr, third


@pytest.mark.parametrize("plant_kwh,verdict", [(10000, True), (100000, None)])
def test_an_effect_not_wholly_quantified_counts_what_is_known(client, migrated,
                                                              plant_kwh, verdict):
    """Two priced copies cost 1000 x 0.2 = 200 kg; the third has no factor, so the
    group's cost is at least 200 kg and not wholly known. Dropped as if nil, the ledger
    read 0 and the gate said no, though 200 kg exceeds 5% of (2000 + 10000) x 0.2 =
    120 kg. Against 5% of (2000 + 100000) x 0.2 = 1020 kg the known 200 kg does not, and
    the unknown copy might: neither yes nor no, and the gate does not pass."""
    hdr, _ = _copies_one_unbound(client, migrated, f"Lower bound {plant_kwh}", plant_kwh)
    led = screen(client, hdr)["misstatement_ledger"]
    (dup,) = findings(client, hdr, "duplicate_row")[1]
    assert (dup["estimated_effect_kg"], dup["effect_quantifiable"]) == (200.0, False)
    materiality = (2000 + plant_kwh) * ELEC * 0.05
    assert led["materiality_kg"] == pytest.approx(materiality)
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert led["uncorrected_unquantifiable"] == 1
    assert led["exceeds_materiality"] is verdict

    st = statement(client, hdr, run(client, hdr)["run"]["id"])
    assert st["statement"]["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert st["statement"]["exceeds_materiality"] is verdict
    exceeded = [b for b in st["blockers"] if "misstatement of 200.0 kgCO2e exceeds" in b]
    unknown = [b for b in st["blockers"] if "cannot be determined" in b]
    assert (len(exceeded), len(unknown)) == ((1, 0) if verdict else (0, 1)), st["blockers"]
    assert any("at least the stated figure" in w for w in st["warnings"]), st["warnings"]
    if unknown:
        assert f"({materiality:.1f} kgCO2e)" in unknown[0]
        assert "POST /mappings/{activity_id}/override" in unknown[0]


def test_the_same_copies_wholly_priced_say_no(client, migrated):
    """The control varies the cause alone: the third copy approved too. Two copies at
    risk, 400 kg, against 5% of (3000 + 100000) x 0.2 = 1030 kg: a determined no."""
    hdr, third = _copies_one_unbound(client, migrated, "Wholly priced", 100000)
    assert client.post(f"/mappings/{third}/approve", headers=hdr).status_code == 200
    led = screen(client, hdr)["misstatement_ledger"]
    assert (led["accumulated_uncorrected_effect_kg"], led["uncorrected_unquantifiable"],
            led["exceeds_materiality"]) == (pytest.approx(400.0), 0, False)
    st = statement(client, hdr, run(client, hdr)["run"]["id"])
    assert st["statement"]["exceeds_materiality"] is False
    assert not any("materiality" in b for b in st["blockers"]), st["blockers"]


# --- UNC-09: every screen is a pass, and a run says whether its data was screened -----

def test_every_screen_records_a_pass(client, migrated):
    hdr, oid = org(client, "U9 passes")
    upload(client, hdr, SITE_AND_COPIES)
    first = screen(client, hdr, materiality_pct=2.0, trivial_floor_pct=0.1)
    second = screen(client, hdr)
    p, q = first.get("screening_pass"), second.get("screening_pass")
    assert p is not None and q is not None, sorted(first)
    assert q["id"] > p["id"]
    assert (p["screened_at"], p["materiality_pct"], p["trivial_floor_pct"]) == \
        (first["screened_at"], 2.0, 0.1)
    assert p["activities_screened"] == 3 and p["screening_version"] == SCREENING_VERSION
    s = migrated()
    try:
        top = s.execute(text("SELECT MAX(id) FROM activities WHERE organisation_id = :o"),
                        {"o": oid}).scalar()
        passes = s.execute(text("SELECT COUNT(*) FROM screening_passes "
                                "WHERE organisation_id = :o"), {"o": oid}).scalar()
    finally:
        s.close()
    assert p["max_activity_id"] == top and passes == 2


def test_a_run_never_screened_says_its_data_was_not_screened(client, migrated):
    """A duplicate and a -400 kWh row, never screened. The statement used to read as a
    clean screen: no blocker, no warning, screened_at null, findings_total 0."""
    hdr, _ = org(client, "U9 never screened")
    upload(client, hdr, SITE_AND_COPIES + [("2025-03-15", "electricity", "Refund", -400)])
    st = statement(client, hdr, run(client, hdr)["run"]["id"])
    assert any("no screening pass was recorded" in w for w in st["warnings"]), st
    assert st["statement"]["screened_at"] is None
    assert st["statement"]["screening_pass_id"] is None
    assert st["statement"]["screened_against_run_data"] is None


def test_a_clean_screen_is_a_fact_on_the_run(client, migrated):
    """The control: screened clean, data unchanged. The statement names the pass, says
    the run's data is the data screened, and carries no warning about either."""
    hdr, _ = org(client, "U9 screened clean")
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 8000)])
    out = screen(client, hdr)
    st = statement(client, hdr, run(client, hdr)["run"]["id"])
    assert st["blockers"] == [] and st["warnings"] == []
    assert st["statement"]["screened_at"] == out["screened_at"]
    assert st["statement"].get("screened_against_run_data") is True, st["statement"]
    assert st["statement"]["screening_pass_id"] == out["screening_pass"]["id"]
    assert (st["statement"]["activities_screened"], st["statement"]["activities_at_freeze"]) \
        == (1, 1)


def _declare_window(c, hdr, aid):
    r = c.post("/activities/coverage_window", headers=hdr, params={
        "coverage_start": "2025-01-01", "coverage_end": "2025-01-31",
        "activity_ids": str(aid)})
    assert r.status_code == 200, r.text


def _declare_series(c, hdr, aid):
    r = c.post("/activities/series_key", headers=hdr,
               params={"series_key": "site-meter", "activity_ids": str(aid)})
    assert r.status_code == 200, r.text


def _delete(c, hdr, aid):
    assert c.delete(f"/activities/{aid}", headers=hdr).status_code == 200


def _upload_more(c, hdr, aid):
    upload(c, hdr, [("2025-03-15", "electricity", "Refund", -400)], fname="later.csv")


@pytest.mark.parametrize("change,stale,count", [
    (_upload_more, True, 3),          # a row added: the -400 kWh the screen never saw
    (_declare_window, True, 2),       # a column the screen reads (the window) changed
    (_delete, True, 1),               # a row deleted
    (_declare_series, False, 2),      # the control: a column the screen never reads
])
def test_a_run_after_its_data_changed_says_it_was_not_screened(client, migrated, change,
                                                               stale, count):
    hdr, oid = org(client, f"U9 stale {change.__name__}")
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 8000),
                         ("2025-02-15", "electricity", "Feb bill", 900)])
    out = screen(client, hdr)
    change(client, hdr, activity_ids(migrated, oid)[-1])
    st = statement(client, hdr, run(client, hdr)["run"]["id"])
    warned = [w for w in st["warnings"] if "after the screening pass of" in w]
    assert bool(warned) is stale, st["warnings"]
    assert st["statement"].get("screened_against_run_data") is (not stale)
    assert (st["statement"]["activities_screened"], st["statement"]["activities_at_freeze"]) \
        == (2, count)
    if stale:
        assert f"({2} activities screened; {count} when this run was computed)" in warned[0]
        assert out["screened_at"] in warned[0]


# --- NEW-1: the pass is the rows the screen checked; the freeze, the run's own data -----

def _commit_from_another_request(Session, change):
    s = Session()
    try:
        change(s)
        s.commit()
    finally:
        s.close()


@pytest.mark.parametrize("race", [True, False])
def test_a_row_committed_while_the_screen_runs_is_not_in_its_pass(client, migrated,
                                                                 monkeypatch, race):
    """A -400 kWh refund is in the table after the screen has read the data and before it
    records its pass. The pass hashed a second read of the table, so it held a row no check
    had seen, and the run, computed from all three, read as screened against its data with
    no blocker. The pass is the two rows the checks read, and the run says its data is not
    the data screened. The control writes nothing meanwhile.

    Another request committed the refund here once. None can now: the screen holds the
    organisation's lock from before its read (tests/test_screening_races.py), so the
    screen's own transaction writes it, just before the pass is recorded."""
    hdr, oid = org(client, f"N1 screen race {race}")
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 8000),
                         ("2025-02-15", "electricity", "Feb bill", 900)])
    site, feb = activity_ids(migrated, oid)
    record = screening_pass.record

    def refund(s):
        s.add(ActivityRecord(organisation_id=oid, date="2025-03-15", category="electricity",
                             subcategory="", description="Refund", quantity=-400.0,
                             unit="kWh", geo="GB", factor_id=s.get(ActivityRecord,
                                                                   site).factor_id))

    def racing(db, organisation_id, **kw):
        refund(db)
        db.flush()
        return record(db, organisation_id, **kw)

    if race:
        monkeypatch.setattr(screening_pass, "record", racing)
    out = screen(client, hdr)
    monkeypatch.undo()
    p = out["screening_pass"]
    assert (out["activities_screened"], p["activities_screened"], p["max_activity_id"]) \
        == (2, 2, feb)
    assert findings(client, hdr)[1] == []
    st = statement(client, hdr, run(client, hdr)["run"]["id"])
    assert st["statement"]["screened_against_run_data"] is (not race)
    assert (st["statement"]["activities_screened"], st["statement"]["activities_at_freeze"]) \
        == (2, 3 if race else 2)
    assert any("after the screening pass of" in w for w in st["warnings"]) is race


@pytest.mark.parametrize("race", [True, False])
def test_data_changed_while_the_run_computes_is_not_called_screened(client, migrated,
                                                                   monkeypatch, race):
    """Screened with the Feb bill on the 0.2 factor, then re-bound to a 0.3 one: the run
    reads that, 8000 x 0.2 + 900 x 0.3 + 2 x 100 x 0.2 = 1910 kg. Another request binds Feb
    back after the run's read and before its freeze, which hashed the data as it stood
    then, the data screened, so the run read as screened against data it was not computed
    from. The freeze cannot tell which data the run read, and says so: None, with the
    warning. The control changes nothing meanwhile, and reads False: the data changed after
    the screen. Either way the duplicate marked corrected is taken as corrected: nothing
    says the run's data is the data the screen found it in."""
    hdr, oid = org(client, f"N1 freeze race {race}")
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 8000),
                         ("2025-02-15", "electricity", "Feb bill", 900),
                         ("2025-03-15", "electricity", "Mar invoice", 100),
                         ("2025-03-15", "electricity", "Mar invoice", 100)])
    _, feb, _, _ = activity_ids(migrated, oid)
    out = screen(client, hdr)
    (dup,) = findings(client, hdr, "duplicate_row")[1]
    dispose(client, hdr, dup["id"], "corrected", "corrected_at_source")
    s = migrated()
    try:
        screened = s.get(ActivityRecord, feb).factor_id
    finally:
        s.close()
    rebind(client, hdr, feb, org_factor(migrated, oid, 0.3))
    read = calc.activities_in_scope
    fired = []

    def back(s):
        s.get(ActivityRecord, feb).factor_id = screened

    def racing(db, organisation_id, period):
        acts = read(db, organisation_id, period)
        if race and not fired:
            fired.append(1)
            _commit_from_another_request(migrated, back)
        return acts

    monkeypatch.setattr(calc, "activities_in_scope", racing)
    res = run(client, hdr)
    monkeypatch.undo()
    assert res["total_co2e"] == pytest.approx(8200 * ELEC + 900 * 0.3)
    st = statement(client, hdr, res["run"]["id"])
    assert st["statement"]["screened_against_run_data"] is (None if race else False)
    assert st["statement"]["accumulated_uncorrected_effect_kg"] == pytest.approx(0.0)
    assert st["statement"]["corrected_counted_as_uncorrected"] == 0
    during = [w for w in st["warnings"] if "while this run was being computed" in w]
    after = [w for w in st["warnings"] if "after the screening pass of" in w]
    assert (len(during), len(after)) == ((1, 0) if race else (0, 1)), st["warnings"]
    assert out["screened_at"] in (during or after)[0]
    assert st["statement"]["activities_at_freeze"] == (None if race else 4)


# --- NEW-4: the remedy a statement prints is one the API accepts ---------------------

def _filed(c, hdr, run_id, words):
    """(the text with `words` as the evidence pack holds it, the pack's content hash)."""
    body = c.get("/assurance/evidence_pack", headers=hdr, params={"run_id": run_id}).json()
    (said,) = [w for w in body["sections"]["11_screening_register"]["warnings"] if words in w]
    return said, body["pack"]["content_hash"]


def test_a_run_in_a_period_is_told_what_a_frozen_period_refuses(client, migrated):
    """A run in a reporting period, computed after its data changed. Its warning ended
    'then recompute', and once the period is frozen the API refuses a new run in it. The
    text it was given instead reads the same before and after the freeze, because the
    evidence pack hashes it, and still does: in the pack, not in the report. The report
    names the call, with the run's period and GWP set, which is followed below as it is
    printed, while the period is open, and gives a run screened against its data. That run
    is what the report names from then on; the period, once frozen, takes no other."""
    hdr, _ = org(client, "N4 frozen period")
    r = client.post("/reporting_periods", headers=hdr, params={
        "label": "CY2025", "start_date": "2025-01-01", "end_date": "2025-12-31"})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 800)])
    screen(client, hdr)
    upload(client, hdr, [("2025-02-15", "electricity", "Feb bill", 800)], fname="later.csv")
    stale = run(client, hdr, reporting_period_id=pid)["run"]["id"]
    late = "after the screening pass of"

    def served():
        (w,) = [w for w in statement(client, hdr, stale)["warnings"] if late in w]
        return w
    before = _filed(client, hdr, stale, late)
    assert before[0].endswith(
        f"Screen with POST /activities/screen, then compute a new run with POST "
        f"/calculate/run?reporting_period_id={pid}; this run's statement stays as it "
        f"was frozen. A frozen reporting period accepts no new run: once period {pid} "
        f"is frozen, this statement is the final record for it"), before[0]
    warned = served()
    assert warned.endswith(
        f". Screen the activities (POST /activities/screen), then recompute the run (POST "
        f"/calculate/run with reporting_period_id={pid} and gwp_set=AR6)"), warned

    assert client.post("/activities/screen", headers=hdr).status_code == 200
    params = dict(re.findall(r"(reporting_period_id|gwp_set)=(\w+)", warned))
    answer = client.post("/calculate/run", headers=hdr, params=params)
    assert answer.status_code == 200, answer.text
    newest = client.get("/runs", headers=hdr).json()["runs"][0]
    assert (newest["id"], newest["reporting_period_id"]) == (answer.json()["run"]["id"], pid)
    again = statement(client, hdr, newest["id"])
    assert again["statement"]["screened_against_run_data"] is True

    assert _filed(client, hdr, stale, late) == before
    assert client.post(f"/reporting_periods/{pid}/freeze", headers=hdr).status_code == 200
    # Section 2 says the period is frozen now, so the hash moves; this text does not.
    assert _filed(client, hdr, stale, late)[0] == before[0]
    assert f"Run #{newest['id']} is a sound, current recomputation" in served()
    refused = client.post("/calculate/run", headers=hdr, params={"reporting_period_id": pid})
    assert refused.status_code == 400 and "frozen" in refused.text


def test_a_run_outside_any_period_is_told_to_compute_a_new_run(client, migrated):
    hdr, _ = org(client, "N4 no period")
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 800)])
    rid = run(client, hdr)["run"]["id"]
    (warned,) = [w for w in statement(client, hdr, rid)["warnings"]
                 if "no screening pass was recorded" in w]
    assert warned.endswith(". Screen the activities (POST /activities/screen), then recompute "
                           "the run (POST /calculate/run with gwp_set=AR6, and with a "
                           "reporting_period_id where the report is of one period)"), warned
    assert _filed(client, hdr, rid, "no screening pass was recorded")[0].endswith(
        "Screen with POST /activities/screen, then compute a new run with POST "
        "/calculate/run; this run's statement stays as it was frozen")


# --- the version stamp: a statement frozen before scr-v2 is read exactly as it was ----

def test_a_statement_frozen_at_scr_v1_reads_as_it_did_after_the_migration(tmp_path):
    """Planted at the previous revision, as the old code froze it, then migrated: the
    report is the scr-v1 one, key for key, and no pass warning is added to a filed run
    (its evidence pack hashes this section). A finding created before the history kept
    reads None, not [], and the pass table starts empty: nothing is invented."""
    path = tmp_path / "v1.db"
    alembic(path, "upgrade", "d41c7a9e2b10")        # the revision this branch's revises
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as c:
        c.execute(text("INSERT INTO organisations (id, name, api_key_hash, "
                       "api_key_revoked) VALUES (1, 'Legacy', :h, 0)"),
                  {"h": main_mod._hash_key("legacykey")})
        c.execute(text("INSERT INTO activities (id, organisation_id, date, category, "
                       "quantity, unit) VALUES (1, 1, '2025-01-15', 'electricity', 5, "
                       "'kWh')"))
        c.execute(text("INSERT INTO calculation_runs (id, organisation_id, status, "
                       "total_co2e, screening_version) VALUES (1, 1, 'complete', 1.0, "
                       "'scr-v1')"))
        c.execute(text(
            "INSERT INTO run_screening_statements (run_id, screening_version, screened_at, "
            "findings_total, findings_open, findings_corrected, findings_accepted, "
            "open_blocking, accumulated_uncorrected_effect_kg, uncorrected_unquantifiable, "
            "materiality_kg, materiality_pct, exceeds_materiality, frozen_at) VALUES "
            "(1, 'scr-v1', NULL, 1, 1, 0, 0, 0, 0.0, 0, 3.0, 5.0, 0, '2026-11-01T00:00:00')"))
        c.execute(text(
            "INSERT INTO activity_findings (organisation_id, activity_id, "
            "related_activity_ids, finding_key, check_code, severity, status, expectation, "
            "threshold, observed, effect_quantifiable, screening_version) VALUES (1, 1, "
            "'[1]', 'k1', 'zero_on_metered_category', 'informational', 'open', 'e', 't', "
            "'o', 1, 'scr-v1')"))
    engine.dispose()
    alembic(path, "upgrade", "head")

    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app)
        hdr = {"X-API-Key": "legacykey"}
        r = c.get("/reports/screening", headers=hdr, params={"run_id": 1})
        assert r.status_code == 200, r.text
        report = r.json()
        listed = c.get("/activities/findings", headers=hdr).json()["findings"]
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
    assert [f.get("disposition_history", "absent") for f in listed] == [None]
    with engine.connect() as conn:
        passes = conn.execute(text("SELECT COUNT(*) FROM screening_passes")).scalar()
    engine.dispose()
    assert report == {
        "assessable": True, "legacy": False, "blockers": [],
        "warnings": ["1 finding(s) were still open and undispositioned when this run was "
                     "computed"],
        "statement": {
            "screening_version": "scr-v1", "screened_at": None, "findings_total": 1,
            "findings_open": 1, "findings_corrected": 0, "findings_accepted": 0,
            "open_blocking": 0, "accumulated_uncorrected_effect_kg": 0.0,
            "uncorrected_unquantifiable": 0, "materiality_kg": 3.0, "materiality_pct": 5.0,
            "exceeds_materiality": False, "frozen_at": "2026-11-01T00:00:00"}}
    assert passes == 0
