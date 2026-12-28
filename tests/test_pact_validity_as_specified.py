"""A received PACT footprint prices nothing outside its validity (Tech Specs v3.0.3, 4.6.1, 7.3).

The validity end is validityPeriodEnd, or referencePeriodEnd plus 3 years, and it is
exclusive. A footprint prices nothing dated after it: not bound, approved, overridden or
run, and a run does not commit a line that came to rest outside it while the run computed.
Each test drives the real app over a migrated SQLite file, with the fixtures and the
journey of tests/test_pact_footprint_as_specified.py.
"""
import pytest

from app.models import ActivityRecord, CalculationRun
from tests.test_pact_footprint_as_specified import (  # noqa: F401  (fixtures)
    CSV_HEAD, _activity, _bind, _doc, _factor, _lines, _materialise, _org, _org_id, _purchase,
    _run, _upload, env, migrated)


# --- pact-numbers-05: validity -----------------------------------------------------------------

EXPIRED_EXPLICIT = {"validityPeriodStart": "2025-01-01T00:00:00Z",
                    "validityPeriodEnd": "2026-01-01T00:00:00Z"}
VALID_EXPLICIT = {"validityPeriodStart": "2026-01-01T00:00:00Z",
                  "validityPeriodEnd": "2027-12-31T00:00:00Z"}


def _expired_default():
    """No validity period, referencePeriodEnd 2021-01-01: valid until 2024-01-01 (7.3)."""
    return _doc({"referencePeriodStart": "2020-01-01T00:00:00Z",
                 "referencePeriodEnd": "2021-01-01T00:00:00Z"})


@pytest.mark.parametrize("case", ["explicit", "default", "control"])
def test_an_activity_dated_after_the_validity_end_is_not_bound(env, case):
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2027-03-01")
    doc = {"explicit": _doc(**EXPIRED_EXPLICIT), "default": _expired_default(),
           "control": _doc(**VALID_EXPLICIT)}[case]
    m = _factor(env, hdr, doc)
    r = _bind(env, hdr, m["factor_id"], aid)
    if case == "control":
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 400, r.text
    reason = r.json()["error"]["context"]["skipped"][0]["reason"]
    until, clause = {"explicit": ("2026-01-01T00:00:00Z", "4.6.1"),
                     "default": ("2024-01-01T00:00:00Z", "7.3")}[case]
    for said in (f"valid until {until}", clause, "2027-03-01"):
        assert said in reason, (said, reason)
    assert _activity(env, aid)["factor_id"] != m["factor_id"]


@pytest.mark.parametrize("date,bound", [("2025-12-31", True), ("2026-01-01", False)])
def test_the_validity_end_is_exclusive(env, date, bound):
    """validityPeriodEnd 2026-01-01T00:00:00Z (excluding, 7.3): the day before is inside."""
    hdr = _org(env)
    aid = _purchase(env, hdr, date=date)
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    assert _bind(env, hdr, m["factor_id"], aid).status_code == (200 if bound else 400)


def test_an_activity_whose_coverage_runs_past_the_validity_end_is_not_bound(env):
    hdr = _org(env)
    aid = _upload(env, hdr, ("2025-06-01", "polymer", "", "purchased polymer", 100, "kg",
                             "DE", "2025-06-01", "2026-01-15"),
                  head=CSV_HEAD + ",coverage_start,coverage_end")[0]
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    r = _bind(env, hdr, m["factor_id"], aid)
    assert r.status_code == 400, r.text
    assert "2026-01-15" in r.json()["error"]["context"]["skipped"][0]["reason"]


@pytest.mark.parametrize("valid", [False, True], ids=["expired", "control_valid"])
def test_an_expired_suggestion_is_not_approved(env, valid):
    """The mapping pass suggests the footprint's factor for a polymer purchase in DE; approving
    it would bind a figure no longer valid for the purchase's date."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if valid else EXPIRED_EXPLICIT)))
    # A footprint is offered to a row that names its supplier (resolver_rules).
    aid = _purchase(env, hdr, date="2027-03-01", sub="Acme Chemicals GmbH")
    assert _activity(env, aid)["suggested"] == m["factor_id"]
    r = env.client.post(f"/mappings/{aid}/approve", headers=hdr)
    if valid:
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 400, r.text
    assert "valid until 2026-01-01T00:00:00Z" in r.json()["detail"], r.json()
    assert _activity(env, aid)["factor_id"] is None


@pytest.mark.parametrize("valid", [False, True], ids=["expired", "control_valid"])
def test_an_expired_footprint_is_not_overridden_onto_an_activity(env, valid):
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2027-03-01")
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if valid else EXPIRED_EXPLICIT)))
    r = env.client.post(f"/mappings/{aid}/override", headers=hdr,
                        params={"factor_id": m["factor_id"]})
    assert r.status_code == (200 if valid else 400), r.text
    assert (_activity(env, aid)["factor_id"] == m["factor_id"]) is valid


@pytest.mark.parametrize("how", ["automatic", "person", "control_valid"])
def test_a_line_resting_on_an_expired_footprint_is_not_priced(env, how):
    """A binding a database already holds: made by the mapping pass (an exact match on
    category, subcategory and geography) before a footprint's factor was bound only by
    request (resolver_rules.pact_only), or by a person before validity was enforced. The
    upload now only suggests the factor, so the binding is planted as either made it. The
    run releases it for review, journalled, as it releases a withdrawn footprint's lines."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if how == "control_valid"
                                  else EXPIRED_EXPLICIT)))
    aid = _purchase(env, hdr, date="2027-03-01", sub="Acme Chemicals GmbH")
    assert _activity(env, aid)["suggested"] == m["factor_id"]      # offered, not bound
    with env.Session() as s:
        a = s.get(ActivityRecord, aid)
        a.factor_id, a.suggested_factor_id = m["factor_id"], None
        a.mapping_status = "overridden" if how == "person" else "auto"
        s.commit()
    run = _run(env, hdr)
    lines = _lines(env, hdr, run["run"]["id"])
    if how == "control_valid":
        assert lines[aid][0] == pytest.approx(200.0)              # 100 kg at 2.0
        return
    assert aid not in lines and run["total_co2e"] == pytest.approx(0.0), run["total_co2e"]
    assert _activity(env, aid) == {
        "factor_id": None, "status": "needs_review", "suggested": None,
        "basis": ("pact_footprint_withdrawn_auto" if how == "automatic"
                  else "pact_footprint_withdrawn")}
    events = env.client.get("/mappings/audit", headers=hdr,
                            params={"activity_id": aid}).json()["events"]
    assert events[-1]["action"] == "unmapped" and events[-1]["actor"] == "engine", events
    assert "valid until 2026-01-01T00:00:00Z" in events[-1]["note"], events[-1]


def test_a_footprint_whose_validity_cannot_be_read_is_never_used(env):
    """validityPeriodEnd 'soon' names no instant: nothing shows the footprint valid for
    any date. Refused by the import or by the materialisation, either way."""
    hdr = _org(env)
    imp = env.client.post("/pact/footprints/import", headers=hdr,
                          json=_doc(validityPeriodEnd="soon"))
    if imp.status_code != 200:
        assert imp.status_code in (400, 422), imp.text
        return
    r = _materialise(env, hdr, imp.json()["id"])
    assert r.status_code == 422, r.text
    assert any("validityPeriodEnd" in p for p in r.json()["problems"]), r.json()


@pytest.mark.parametrize("outside", [True, False],
                         ids=["coverage_past_the_end", "control_coverage_inside"])
def test_a_line_moved_outside_validity_while_the_run_computes_is_not_priced(
        env, monkeypatch, outside):
    """The release before a run looks once. Another request committing after it looked
    can put a line outside its footprint's validity before the run commits: a coverage
    window widened past the end (POST /activities/coverage_window rewrites a bound row).
    An upload's mapping pass binds no footprint's factor (resolver_rules.pact_only), and a
    bind or an approval checks validity as it writes. The run looks again as it commits
    and computes again, and the second release finds the line. The control makes the same
    write inside the validity, which ends at 2026-01-01T00:00:00Z: priced once, 100 kg at
    2.0 = 200."""
    import app.services.pact_expiry as pact_expiry
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    aid = _purchase(env, hdr, date="2025-06-01")
    assert _bind(env, hdr, m["factor_id"], aid).status_code == 200

    def competing_write():
        """Another request, with its own session, committing now."""
        r = env.client.post("/activities/coverage_window", headers=hdr, params={
            "coverage_start": "2025-06-01", "activity_ids": str(aid),
            "coverage_end": "2026-03-01" if outside else "2025-12-31"})
        assert r.status_code == 200, r.text

    original, releases = pact_expiry.release_expired_bindings, []

    def release_then_write(db, organisation_id):
        released = original(db, organisation_id)
        releases.append(released)
        if len(releases) == 1:
            competing_write()
        return released
    monkeypatch.setattr(pact_expiry, "release_expired_bindings", release_then_write)
    run = _run(env, hdr)
    lines = _lines(env, hdr, run["run"]["id"])
    if not outside:
        assert len(releases) == 1, releases                       # computed once
        assert lines[aid][0] == pytest.approx(200.0)
        return
    assert aid not in lines and run["total_co2e"] == pytest.approx(0.0), lines
    assert len(releases) == 2, releases                           # computed again
    assert _activity(env, aid) == {
        "factor_id": None, "status": "needs_review", "suggested": None,
        "basis": "pact_footprint_withdrawn"}
    events = env.client.get("/mappings/audit", headers=hdr,
                            params={"activity_id": aid}).json()["events"]
    assert events[-1]["action"] == "unmapped" and events[-1]["actor"] == "engine", events
    assert "valid until 2026-01-01T00:00:00Z" in events[-1]["note"], events[-1]


@pytest.mark.parametrize("read,now,found", [
    ("2026-03-01", "2025-12-31", True),      # the run read it outside; narrowed since
    ("2025-12-31", "2026-03-01", True),      # the run read it inside; widened since
    ("2025-12-31", "2025-12-31", False)],    # CONTROL: inside both times
    ids=["outside_as_read", "outside_now", "control_inside_both"])
def test_the_last_look_asks_of_the_activity_as_read_and_as_it_stands(env, read, now, found):
    """The look reads each activity a line priced twice: the session's object, as the run
    read it, and the row as it stands. On PostgreSQL a write can commit between the two;
    here another session's commit, after this one read the row, stands in for it. The
    validity ends at 2026-01-01T00:00:00Z, so a window to 2026-03-01 runs past it."""
    import app.services.pact_expiry as pact_expiry
    lines_outside_validity = getattr(pact_expiry, "lines_outside_validity", None)
    assert lines_outside_validity is not None, "the run's last look never asks about validity"
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2025-06-01")
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    assert _bind(env, hdr, m["factor_id"], aid).status_code == 200
    run_id = _run(env, hdr)["run"]["id"]          # one line on the footprint's factor

    def window(end):
        r = env.client.post("/activities/coverage_window", headers=hdr, params={
            "coverage_start": "2025-06-01", "coverage_end": end, "activity_ids": str(aid)})
        assert r.status_code == 200, r.text
    window(read)
    with env.Session() as s:
        # Held, as compute_co2e holds the activities it read while it commits: the identity
        # map keeps only what something references.
        as_read = s.get(ActivityRecord, aid)
        assert as_read.coverage_end == read
        window(now)                                                 # committed since
        out = lines_outside_validity(s, _org_id(env, hdr), [run_id])
        assert as_read.coverage_end == read                         # still as read
    assert [o["activity_id"] for o in out] == ([aid] if found else []), out
    assert all(o["valid_until"] == "2026-01-01T00:00:00Z" for o in out), out


def test_a_run_that_meets_it_on_every_attempt_writes_nothing_and_says_so(env, monkeypatch):
    """Each attempt's look finds a priced line outside its footprint's validity. After
    ATTEMPTS of them the run is refused with a 503 naming the footprint, and nothing of any
    attempt is written: no run, and the line still bound as it was."""
    import app.services.pact_expiry as pact_expiry
    from app.services.pact_withdrawal import ATTEMPTS
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2025-06-01")
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    assert _bind(env, hdr, m["factor_id"], aid).status_code == 200
    tries = []

    def always(db, organisation_id, run_ids):
        tries.append(run_ids)
        return [{"pf_id": "urn:moved", "activity_id": aid, "reason": "moved meanwhile",
                 "valid_until": "2026-01-01T00:00:00Z"}]
    monkeypatch.setattr(pact_expiry, "lines_outside_validity", always, raising=False)
    r = env.client.post("/calculate/run", headers=hdr)
    assert r.status_code == 503, r.text
    assert len(tries) == ATTEMPTS, tries
    context = r.json()["error"]["context"]
    assert [o["pf_id"] for o in context.get("outside_validity", [])] == ["urn:moved"], context
    assert context["withdrawn"] == [], context
    assert "urn:moved came to rest outside the footprint's validity" in r.json()["detail"]
    with env.Session() as s:
        assert s.query(CalculationRun).count() == 0
    assert _activity(env, aid)["factor_id"] == m["factor_id"]


@pytest.mark.parametrize("met", ["withdrawn", "outside_validity", "both"])
def test_the_demo_seed_names_what_the_run_does(env, monkeypatch, met):
    """POST /demo/seed computes through the same wrapper and gives the same 503. Its
    message named the footprint a line came to rest outside the validity of, and its
    context held `withdrawn` alone: [] here, so a client reading the context was told
    that nothing had moved. The two answers now carry the same lists."""
    import app.services.pact_expiry as pact_expiry
    import app.services.pact_withdrawal as pact_withdrawal
    gone = [{"factor_id": 1, "pf_id": "urn:gone", "reason": "withdrawn meanwhile"}]
    moved = [{"pf_id": "urn:moved", "activity_id": 1, "reason": "moved meanwhile",
              "valid_until": "2026-01-01T00:00:00Z"}]
    expected = {"withdrawn": gone if met != "outside_validity" else [],
                "outside_validity": moved if met != "withdrawn" else [],
                "voided": []}                      # no activity was voided meanwhile
    monkeypatch.setattr(pact_withdrawal, "_withdrawn_lines",
                        lambda *a: expected["withdrawn"])
    monkeypatch.setattr(pact_expiry, "lines_outside_validity",
                        lambda *a: expected["outside_validity"])
    for path in ("/calculate/run", "/demo/seed"):
        r = env.client.post(path, headers=_org(env))
        assert r.status_code == 503, r.text
        context = dict(r.json()["error"]["context"])
        assert context.pop("message") == r.json()["detail"]
        assert bool(context.pop("failed_step", None)) == (path == "/demo/seed")
        assert context == expected, (path, context)
        for named in expected["withdrawn"] + expected["outside_validity"]:
            assert named["pf_id"] in r.json()["detail"], path
    with env.Session() as s:
        assert (s.query(CalculationRun).count(), s.query(ActivityRecord).count()) == (0, 0)
