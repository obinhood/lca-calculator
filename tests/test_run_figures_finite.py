"""A figure computed from finite inputs that overflows is never committed or shown as inf.

Finite, accepted inputs overflowed: 1e308 L of diesel at 2.5 kg/L is 2.5e308 kg, past the
largest float (1.797e308). POST /calculate/run then answered 500, yet the run was already
committed as 'complete' with total_co2e=inf, and from then on GET /runs and the reads
below answered 500 while the exports printed 'inf'. Now:
- the run is refused with a 422 naming the activity, position or Scope 3 category whose
  figure is not finite, or the largest lines of a pool that overflows, and nothing of it
  is committed (services/finite.guard_run, registered by calc.compute_co2e);
- a run stored before that check is still served: each figure that is not finite is
  null, the document says why, and no verdict that said ready still does.
"""
import io
import json
import math
import re

import pytest
from sqlalchemy import text

from app.models import ActivityRecord
from app.services import calc
from app.services.filed_document import OWN_VERDICTS
from tests.finite_util import (  # noqa: F401  (fixtures)
    activity, body, detail, factor, fenv, fenv_both, finite_migrated, legacy_position,
    period, stored)
from tests.postgres_util import postgres_engine, postgres_templates  # noqa: F401

FLOAT_MAX = 1.7976931348623157e308


def _run(e, pid):
    return e.c.post("/calculate/run", headers=e.hdr, params={"reporting_period_id": pid})


def _nothing_committed(e):
    assert stored(e, "select count(*) from calculation_runs") == [(0,)]
    assert stored(e, "select count(*) from emission_line_items") == [(0,)]


def test_a_line_that_overflows_refuses_the_run_naming_its_activity(fenv_both):
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    big = activity(e, f, 1e308)
    assert math.isinf(1e308 * 2.5)                     # 2.5e308 kg > FLOAT_MAX
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    assert f"activity {big}: co2e inf" in detail(r), detail(r)
    _nothing_committed(e)
    # The remedy it prints is one the API accepts: no run froze the row, so it can go.
    fix = f"remove it with DELETE /activities/{big}?reason=correction"
    assert fix in detail(r), detail(r)
    gone = e.c.delete(f"/activities/{big}", headers=e.hdr, params={"reason": "correction"})
    assert gone.status_code == 200, gone.text
    assert _run(e, pid).status_code == 200


def test_a_row_a_run_froze_is_put_right_and_the_run_asked_for_again(fenv_both):
    """5 L at 2.5 kg/L was filed, and the row's quantity is 1e308 now. "Compute the run
    again" named no call, and a bare one is a run of no period under AR6: the text names the
    period and the GWP set it was asked for with. 4 L in the row's place is 10 kg."""
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    row = activity(e, f, 5.0)
    assert _run(e, pid).status_code == 200
    with e.Session() as s:
        s.get(ActivityRecord, row).quantity = 1e308
        s.commit()
    said = detail(_run(e, pid))
    assert f"void it with POST /activities/{row}/void" in said, said
    asked = re.search(r"compute the run again \(POST /calculate/run with ([^)]*)\)", said)
    assert asked and asked[1] == f"reporting_period_id={pid} and gwp_set=AR6", said
    v = e.c.post(f"/activities/{row}/void", headers=e.hdr, json={"reason": "A slipped exponent."})
    assert v.status_code == 200, v.text
    activity(e, f, 4.0)
    done = e.c.post("/calculate/run", headers=e.hdr,
                    params=dict(re.findall(r"(\w+)=(\w+)", asked[1])))
    assert done.status_code == 200, done.text
    assert body(done)["total_co2e"] == pytest.approx(10.0)


def test_a_finite_line_is_computed_and_committed(fenv_both):
    """The control: 5 L at 2.5 kg/L is 12.5 kg, committed and listed."""
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    assert _run(e, pid).status_code == 200
    runs = body(e.c.get("/runs", headers=e.hdr))["runs"]
    assert [(x["status"], x["total_co2e"]) for x in runs] == [("complete", 12.5)]


def test_a_pool_that_overflows_though_each_line_is_finite_names_its_largest_lines(fenv_both):
    """9e307 L at 1.0 kg/L is a finite 9e307 kg line; two of them total 1.8e308 kg."""
    e = fenv_both
    pid, f = period(e), factor(e, value=1.0)
    first, second = activity(e, f, 9e307), activity(e, f, 9e307)
    assert 9e307 < FLOAT_MAX and math.isinf(9e307 + 9e307)
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    said = detail(r)
    assert "the run: total_co2e inf" in said, said
    assert f"activity {first} (9e+307 kg)" in said and f"activity {second} (9e+307 kg)" in said
    _nothing_committed(e)
    # No line is at fault alone, so the remedy is each of its largest lines', and taking
    # either away leaves a total a float holds.
    for aid in (first, second):
        assert f"activity {aid}: remove it with DELETE /activities/{aid}?reason=correction" \
            in said, said
    gone = e.c.delete(f"/activities/{first}", headers=e.hdr, params={"reason": "correction"})
    assert gone.status_code == 200, gone.text
    assert _run(e, pid).status_code == 200
    # Its screening statement holds 5 % of the 9e307 kg left: 9e307 x 5.0 overflows a
    # float before the /100, and refused this finite run as an inf materiality.
    with e.Session() as s:
        held = s.execute(text("select materiality_kg from run_screening_statements")).all()
    assert held == [(9e307 / 100.0 * 5.0,)], held


def test_a_financed_line_that_overflows_refuses_the_run_naming_its_position(fenv_both):
    """1.797693134862316e305 outstanding over 100 attributes 1.797693134862316e303 of the
    investee; at 100 t that is 1.797693134862316e305 t, and 1.797693134862316e308 kg. The
    write now refuses such a position, so this one was stored before it did."""
    e = fenv_both
    outstanding = 1.797693134862316e305
    assert math.isinf(outstanding / 100 * 100 * 1000.0)
    held = legacy_position(e, outstanding, 100)
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    assert f"financed position {held}: co2e inf" in detail(r), detail(r)
    _nothing_committed(e)
    # No route corrects or removes a position: the remedy it prints is the run without
    # financed emissions, and that run is the 5 L at 2.5 kg/L, 12.5 kg.
    fix = (f"POST /calculate/run with reporting_period_id={pid}, gwp_set=AR6 and "
           f"include_financed=false")
    assert fix in detail(r), detail(r)
    done = e.c.post("/calculate/run", headers=e.hdr,
                    params={"reporting_period_id": pid, "include_financed": "false"})
    assert done.status_code == 200, done.text
    assert stored(e, "select total_co2e, financed_co2e from calculation_runs") == [
        (12.5, None)]


def test_a_stored_removal_that_overflows_is_named_with_the_void_that_takes_it_out(fenv_both):
    """1e306 tCO2e x 1,000 kg is past the largest double. POST /removals refuses it now, and
    a row stored before it did said "no route the API offers corrects or removes it", which
    POST /removals/{id}/void does."""
    from app.models import RemovalRecord
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    r = e.c.post("/removals", headers=e.hdr, params={
        "removal_category": "technological", "method": "dac", "scope": "1",
        "quantity_tco2e": 5, "quantification_method": "metered", "reporting_period_id": pid,
        "as_of_date": "2025-06-01"})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    with e.Session() as db:
        db.query(RemovalRecord).filter_by(id=rid).update({"quantity_tco2e": 1e306})
        db.commit()
    refused = _run(e, pid)
    assert refused.status_code == 422, refused.text
    said = detail(refused)
    assert f"POST /removals/{rid}/void" in said and "no route" not in said, said
    v = e.c.post(f"/removals/{rid}/void", headers=e.hdr, json={"reason": "A slipped exponent."})
    assert v.status_code == 200, v.text
    assert _run(e, pid).status_code == 200


def test_a_stored_scope3_screen_holding_nan_refuses_the_run_naming_its_category(fenv_both):
    """A declaration stored before the write refused NaN: the run freezes its criteria,
    and a frozen NaN is not a figure the run may commit."""
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    made = e.c.post("/scope3/declarations", headers=e.hdr, params={
        "reporting_period_id": pid, "category": 1, "status": "included",
        "criteria_json": '{"size": 1}'},
        json={"method_description": "spend-based EEIO over the year's supplier invoices"})
    assert made.status_code == 200, made.text
    with e.Session() as s:                        # the legacy row, past the write gate
        s.execute(text("update scope3_category_declarations set criteria = :c"),
                  {"c": '{"size": NaN}'})
        s.commit()
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    assert "Scope 3 category 1: criteria.size" in detail(r), detail(r)
    _nothing_committed(e)
    # The remedy it prints is the declaration again, which replaces the stored one.
    fix = f"POST /scope3/declarations?reporting_period_id={pid}&category=1"
    assert fix in detail(r), detail(r)
    again = e.c.post("/scope3/declarations", headers=e.hdr, params={
        "reporting_period_id": pid, "category": 1, "status": "included",
        "criteria_json": '{"size": 1}'},
        json={"method_description": "spend-based EEIO over the year's supplier invoices"})
    assert again.status_code == 200, again.text
    assert _run(e, pid).status_code == 200


# --- a run stored before the guard ----------------------------------------------------

class _NoGuard:
    """calc.compute_co2e as it was before the guard: nothing checks what it flushes."""

    def __init__(self, *_):
        pass

    def stop(self):
        pass


def _diesel_run(e, monkeypatch, litres):
    """A run over one diesel row at 2.5 kg/L. 1e308 L is the repro's row, and its run is
    what the unguarded engine committed: the real calc makes it with only the guard off.
    The activity is left as it was, so neither run is stale."""
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, litres)
    with monkeypatch.context() as m:
        m.setattr(calc, "guard_run", _NoGuard, raising=False)
        _run(e, pid)                          # a 500 before the fix; the run is committed
    total = 12.5 if litres == 5.0 else math.inf
    assert stored(e, "select status, total_co2e, total_co2e_market from calculation_runs"
                  ) == [("complete", total, total)]
    return stored(e, "select id from calculation_runs")[0][0]


# Measured, not named: the reports one of whose figures is computed from the run's
# emissions or energy (each nulls at least one figure over the 1e308 L run). A report
# that states none (pcaf, sfdr_pai, tnfd, sbtn read other tables) is in the reads only.
REPORTS = ("cdp", "csddd", "ecovadis", "esos", "esrs_e1", "ets_mrv", "gri", "issb_s2",
           "neutrality", "removals", "sb253", "scope3_inventory", "secr", "tcfd")
# The verdicts that are ready over the 5 L run and computed from a figure the 1e308 L
# run holds as inf.
WAS_READY = {"ecovadis": "assessment_ready", "esos": "report_ready",
             "removals": "disclosure_ready"}


def _inf_tokens(text_):
    """Every 'inf', 'nan' or 'Infinity' a document prints as a word: '0.0125 + inf' too."""
    return re.findall(r"(?i)(?<![a-z])(?:infinity|inf|nan)(?![a-z])", text_)


def _pdf_text(content):
    from pypdf import PdfReader
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(content)).pages)


def test_a_stored_inf_run_is_listed_with_its_figures_null_and_the_reason(fenv_both,
                                                                         monkeypatch):
    e = fenv_both
    rid = _diesel_run(e, monkeypatch, 1e308)
    r = e.c.get("/runs", headers=e.hdr)
    assert r.status_code == 200, r.text
    got = r.json()
    assert [(x["id"], x["total_co2e"], x["total_co2e_market"]) for x in got["runs"]] == [
        (rid, None, None)]
    assert got["non_finite_figures"]["paths"] == ["runs[0].total_co2e",
                                                  "runs[0].total_co2e_market"]
    assert "not finite" in got["non_finite_figures"]["reason"]


def test_every_read_of_a_stored_inf_run_answers_with_nulls_never_a_500(fenv, monkeypatch):
    rid = _diesel_run(fenv, monkeypatch, 1e308)
    # The screening ledger summed the row's 1e308 L x 2.5 kg/L into its inventory, and
    # froze an inf materiality; the engine now reads that effect as undeterminable, so
    # the statement such a run froze is written here as it was.
    with fenv.Session() as s:
        s.execute(text("update run_screening_statements set materiality_kg = :inf"),
                  {"inf": math.inf})
        s.commit()
    reads = ["/runs", "/results/summary", f"/runs/{rid}/lineage", f"/runs/{rid}/uncertainty",
             "/activities/findings", "/reports/screening", "/organisations/export",
             f"/assurance/evidence_pack?run_id={rid}"]
    reads += [f"/reports/{k}?run_id={rid}" for k in REPORTS]
    reads += [f"/reports/{k}" for k in ("pcaf", "sfdr_pai", "tnfd", "sbtn")]
    answered = {u: fenv.c.get(u, headers=fenv.hdr) for u in reads}
    assert {u: r.status_code for u, r in answered.items() if r.status_code != 200} == {}
    for u, r in answered.items():                 # RFC 8259: no NaN or Infinity token
        json.loads(r.text, parse_constant=_no_constant)
        if u.startswith("/reports/"):
            assert _inf_tokens(r.text) == [], u
    screen = answered["/reports/screening"].json()    # a gated document: says why there
    assert screen["non_finite_figures"]["reason"] in screen["blockers"]


def _no_constant(token):
    raise AssertionError(f"the body holds the non-JSON number {token}")


def test_a_report_over_a_stored_inf_run_says_why_and_its_exports_print_no_inf(fenv,
                                                                             monkeypatch):
    rid = _diesel_run(fenv, monkeypatch, 1e308)
    for key in REPORTS:
        got = fenv.c.get(f"/reports/{key}", headers=fenv.hdr, params={"run_id": rid})
        assert got.status_code == 200, (key, got.text[:200])
        rep = got.json()
        lost = rep["non_finite_figures"]
        assert lost["count"] >= 1 and lost["reason"] in rep["blockers"], key
        assert _inf_tokens(got.text) == [], key
        csv_r = fenv.c.get(f"/export/{key}", headers=fenv.hdr,
                           params={"run_id": rid, "format": "csv"})
        assert csv_r.status_code == 200, (key, csv_r.text[:300])
        assert _inf_tokens(csv_r.text) == [], key
        assert "non_finite_figures" in csv_r.text, key
        pdf = fenv.c.get(f"/export/{key}", headers=fenv.hdr,
                         params={"run_id": rid, "format": "pdf"})
        assert (pdf.status_code, pdf.content[:5]) == (200, b"%PDF-"), key
        printed = _pdf_text(pdf.content)              # the not-ready banner, in its words
        assert OWN_VERDICTS.get(key, ("", "", "DRAFT"))[2] in printed, key
        assert _inf_tokens(printed) == [], key


@pytest.mark.parametrize("litres", [5.0, 1e308])
def test_no_working_is_shown_for_a_figure_that_is_not_finite(fenv, monkeypatch, litres):
    """SECR printed 'figures[0].expression,inf + 0' and inf == inf ticked a stated figure
    as reconciling. Over 1e308 L each figure computed from the inf line is refused, with
    why; over 5 L the same figures show their working."""
    rid = _diesel_run(fenv, monkeypatch, litres)
    got = fenv.c.get("/reports/secr", headers=fenv.hdr, params={"run_id": rid})
    assert got.status_code == 200, got.text[:200]
    figures = {d["figure"]: d for d in got.json()["derivations"]["figures"]}
    s12 = figures["Scope 1 + 2 (location-based)"]
    if litres == 5.0:
        assert (s12["expression"], s12["reconciles"]) == ("0.0125 + 0", True)
    else:
        assert (s12["operation"], s12["expression"], s12["reconciles"]) == (
            "blocked", "calculation refused", False)
        assert "is not a finite number" in s12["reconciliation_error"], s12
        assert "Scope 1 + 2 (location-based)" in got.json()["derivations"][
            "calculations_refused"]


@pytest.mark.parametrize("litres", [5.0, 1e308])
def test_the_plain_text_summary_never_prints_inf(fenv, monkeypatch, litres):
    rid = _diesel_run(fenv, monkeypatch, litres)
    got = fenv.c.get("/reports/summary.txt", headers=fenv.hdr, params={"run_id": rid})
    assert got.status_code == 200, got.text[:200]
    if litres == 5.0:
        assert got.text.startswith("Total (location-based): 12.50 kgCO2e\n")
        assert "NOT STATED" not in got.text
    else:
        assert got.text.startswith("Total (location-based): not stated (not a finite "
                                   "number)\n")
        assert "\nNOT STATED: " in got.text and _inf_tokens(got.text) == []


def test_the_plain_text_summary_sums_no_line_it_cannot_state(fenv_both, monkeypatch):
    """Under each split the text says what the printed lines sum to, and over lines that
    are not finite there is no such sum: over a legacy run holding +inf in one scope and
    -inf in another, adding them was a 500 (decimal.InvalidOperation), and over NaN the
    text printed nan and called the total mismatched. NOT STATED says why instead."""
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    for _ in range(2):
        activity(e, f, 1e308)
    with monkeypatch.context() as m:
        m.setattr(calc, "guard_run", _NoGuard, raising=False)
        _run(e, pid)                          # committed as the unguarded engine did
    (lid,), _ = stored(e, "select id from emission_line_items where method = 'location' "
                          "order by id")
    with e.Session() as s:
        s.execute(text("update emission_line_items set scope = '2', co2e = :v where id = :i"),
                  {"v": -math.inf, "i": lid})
        s.commit()
    assert sorted(stored(e, "select scope, co2e from emission_line_items "
                            "where method = 'location'")) == [("1", math.inf), ("2", -math.inf)]
    got = e.c.get("/reports/summary.txt", headers=e.hdr)
    assert got.status_code == 200, got.text[:300]
    assert "\nNOT STATED: " in got.text and "sum to" not in got.text, got.text


@pytest.mark.parametrize("litres", [5.0, 1e308])
@pytest.mark.parametrize("key", sorted(WAS_READY))
def test_a_verdict_ready_over_a_finite_run_is_not_over_its_inf_counterpart(fenv, monkeypatch,
                                                                           key, litres):
    """The same report over two runs that differ only in the diesel quantity: ready over
    5 L; over 1e308 L its figures are null, the reason is a blocker, and it is not ready."""
    rid = _diesel_run(fenv, monkeypatch, litres)
    got = fenv.c.get(f"/reports/{key}", headers=fenv.hdr, params={"run_id": rid})
    assert got.status_code == 200, got.text[:200]
    rep = got.json()
    if litres == 5.0:
        assert rep[WAS_READY[key]] is True and "non_finite_figures" not in rep
    else:
        assert rep[WAS_READY[key]] is False
        assert rep["non_finite_figures"]["reason"] in rep["blockers"]


def test_no_neutrality_claim_is_within_tolerance_over_an_infinite_residual(fenv, monkeypatch):
    """inf <= inf: an infinite residual passed an infinite tolerance, and the report
    warned 'neutral WITHIN TOLERANCE: a residual of inf tCO2e remains'."""
    rid = _diesel_run(fenv, monkeypatch, 1e308)
    got = fenv.c.get("/reports/neutrality", headers=fenv.hdr, params={"run_id": rid})
    assert got.status_code == 200, got.text[:200]
    rep = got.json()
    assert rep["neutral"] is None and rep["neutral_within_tolerance_only"] is None
    assert rep["claim_supportable"] is False
    assert not any("WITHIN TOLERANCE" in w for w in rep.get("claim_warnings") or [])
    assert any("not a finite number" in b for b in rep["blockers"]), rep["blockers"]


def test_a_finite_run_reads_as_before(fenv, monkeypatch):
    """The control for the reads above: over the 5 L run the reports carry its figures,
    and nothing says a figure was lost."""
    rid = _diesel_run(fenv, monkeypatch, 5.0)
    rep = body(fenv.c.get("/reports/sb253", headers=fenv.hdr, params={"run_id": rid}))
    assert rep["emissions_tco2e"]["scope1"] == 0.0125 and "non_finite_figures" not in rep
    neutral = body(fenv.c.get("/reports/neutrality", headers=fenv.hdr))
    assert (neutral["residual_tco2e"], neutral["neutral"]) == (0.0125, False)
    assert not any("not a finite number" in b for b in neutral["blockers"])


def test_an_activity_a_run_froze_is_named_with_the_void_that_takes_it_out(fenv, monkeypatch):
    """The run stored before the guard froze the 1e308 L row: DELETE keeps it (409 for
    mode=hard; mode=auto redacts its text only), so the refusal names the remedy the API
    takes. Called as printed, it leaves the run what the corrected row makes: 5 L x 2.5 =
    12.5 kg. Before, the only way out it could name was a period that excluded the row."""
    rid = _diesel_run(fenv, monkeypatch, 1e308)
    aid = stored(fenv, "select id from activities")[0][0]
    pid = stored(fenv, "select id from reporting_periods")[0][0]
    r = _run(fenv, pid)
    assert r.status_code == 422, r.text
    said = detail(r)
    assert f"activity {aid}: run(s) {rid} froze it" in said, said
    assert f"void it with POST /activities/{aid}/void" in said and "`reason`" in said, said
    assert "no route" not in said, said
    assert f"remove it with DELETE /activities/{aid}" not in said, said
    hard = fenv.c.delete(f"/activities/{aid}", headers=fenv.hdr,
                         params={"mode": "hard", "reason": "correction"})
    assert hard.status_code == 409, hard.text
    voided = fenv.c.post(f"/activities/{aid}/void", headers=fenv.hdr,
                         json={"reason": "1e308 L was a typing mistake for 5 L"})
    assert voided.status_code == 200, voided.text
    assert voided.json()["runs_that_froze_it"] == [rid]
    activity(fenv, stored(fenv, "select factor_id from activities")[0][0], 5.0)
    again = _run(fenv, pid)
    assert again.status_code == 200, again.text
    assert stored(fenv, "select total_co2e from calculation_runs order by id desc limit 1"
                  ) == [(12.5,)]


def _sha(pack, run_id, kind, extra_key):
    """A stamp as the pack's hash_note says it is taken: SHA-256 over the pack version,
    the run, the hashed sections and the block beside them, as served."""
    import hashlib
    keys = pack["pack"]["hashed_sections"][kind]
    payload = {"v": pack["pack"]["pack_version"], "run": run_id,
               "sections": {k: pack["sections"][k] for k in keys if k in pack["sections"]}}
    if pack[extra_key] is not None:
        payload[extra_key] = pack[extra_key]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


@pytest.mark.parametrize("litres", [5.0, 1e308])
def test_the_evidence_pack_stamps_cover_the_body_they_are_served_in(fenv, monkeypatch,
                                                                    litres):
    """Over the 1e308 L run the stamps were taken over the inf figures, and the body was
    served with them null: no assuror could re-derive content_hash from what they hold.
    Each stamp now covers the body as served, over 5 L exactly as before."""
    rid = _diesel_run(fenv, monkeypatch, litres)
    got = fenv.c.get("/assurance/evidence_pack", headers=fenv.hdr, params={"run_id": rid})
    assert got.status_code == 200, got.text[:300]
    pack = got.json()
    assert pack["pack"]["content_hash"] == _sha(pack, rid, "content_hash", "evidence_gaps")
    assert pack["pack"]["current_state_hash"] == _sha(pack, rid, "current_state_hash",
                                                      "current_state")
    # Voiding the row the run froze moves the second and not the first: the run is as it
    # was, and the stamp of the body served as null is held like any other.
    aid = stored(fenv, "select id from activities")[0][0]
    assert fenv.c.post(f"/activities/{aid}/void", headers=fenv.hdr,
                       json={"reason": "typed wrong"}).status_code == 200
    after = fenv.c.get("/assurance/evidence_pack", headers=fenv.hdr,
                       params={"run_id": rid}).json()
    assert after["sections"]["7_completeness_controls"]["stale"] is True
    assert after["pack"]["content_hash"] == pack["pack"]["content_hash"]
    assert after["pack"]["current_state_hash"] != pack["pack"]["current_state_hash"]
    lost = pack.get("non_finite_figures")
    if litres == 5.0:
        assert lost is None
    else:
        assert lost["count"] >= 1 and _inf_tokens(got.text) == []


@pytest.mark.parametrize("litres", [5.0, 1e308])
def test_no_interval_is_drawn_around_a_line_that_is_not_finite(fenv, monkeypatch, litres):
    """The inf line was propagated as 0.0 kg: available, a deterministic total of 0.0 and
    an interval of 0..0, an unknown stated as a zero. It is now unavailable, with why;
    over 5 L at 2.5 kg/L the total is 12.5 kg as before."""
    rid = _diesel_run(fenv, monkeypatch, litres)
    for url, params in ((f"/runs/{rid}/uncertainty", {}),
                        ("/reports/uncertainty", {"run_id": rid})):
        got = fenv.c.get(url, headers=fenv.hdr, params=params)
        assert got.status_code == 200, (url, got.text[:300])
        u = got.json()
        if litres == 5.0:
            assert (u["available"], u["deterministic_total_co2e_kg"]) == (True, 12.5), url
        else:
            assert u["available"] is False and "interval" not in u, (url, u)
            assert "deterministic_total_co2e_kg" not in u, (url, u)
            assert "is not a finite number" in u["reason"], (url, u)
    xw = body(fenv.c.get("/results/summary", headers=fenv.hdr, params={"run_id": rid}))
    status = xw["data_quality"]["crosswalk"]["status"]
    assert status == ("none_declared" if litres == 5.0 else "not_determined"), xw[
        "data_quality"]["crosswalk"]
