"""A line released for review by a withdrawal, as a person meets it in the queue.

The release (services/pact_withdrawal.py) leaves the line awaiting review with no factor,
no suggestion, and the basis `pact_footprint_withdrawn`, which is why it is there. What a
person does next must read true: approving has nothing to approve, and says why rather
than that the line is not awaiting review, and a person's override replaces the reason
the line was queued, not keeps it, as an override's journal entry and evidence would.

Each case is paired with its control: the same call on a line no withdrawal touched.
"""
import pytest

from app.models import ActivityRecord, MappingAuditEvent
from tests.meter_register_util import api
from tests.test_pact_factor import _doc
from tests.test_pact_withdrawn_footprint import _activity_row, _footprint, _purchase, _run


@pytest.fixture
def env():
    yield from api()


def _released(env):
    """A line bound to footprint A while it was Active, then released by A's correction:
    (its id, A's factor, the industry factor it started on)."""
    c, hdr = env["client"], env["hdr"]
    aid = _purchase(env)
    with env["Session"]() as db:
        industry = db.get(ActivityRecord, aid).factor_id
    fp = _footprint(env, False)                      # A materialised, still Active
    assert c.post(f"/pact/factors/{fp['fid']}/bind", headers=hdr,
                  params={"activity_ids": str(aid)}).status_code == 200
    b = c.post("/pact/footprints/import", headers=hdr,
               json=_doc(precedingPfIds=[fp["a"]], pcf={"pcfExcludingBiogenicUptake": "38.0"}))
    assert b.status_code == 200 and b.json()["bindings_released"] == 1, b.text
    assert _activity_row(env, aid) == {"factor_id": None, "status": "needs_review",
                                       "basis": "pact_footprint_withdrawn", "suggested": None}
    return aid, fp["fid"], industry


@pytest.mark.parametrize("released", [True, False], ids=["released", "control_auto"])
def test_approving_a_released_line_says_there_is_nothing_to_approve_and_why(env, released):
    c, hdr = env["client"], env["hdr"]
    if released:
        aid, _, _ = _released(env)
    else:
        aid = _purchase(env)                         # mapped automatically: not in the queue
    queue = [q["activity_id"] for q in
             c.get("/mappings/review", headers=hdr).json()["activities"]]
    assert (aid in queue) is released
    before = _activity_row(env, aid)
    r = c.post(f"/mappings/{aid}/approve", headers=hdr)
    assert r.status_code == 400, r.text
    assert _activity_row(env, aid) == before
    if not released:
        assert r.json()["detail"] == "activity is not awaiting review"
        return
    detail = r.json()["detail"]
    assert "not awaiting review" not in detail, detail
    for said in ("no suggestion to approve", "withdrawn", "/pact/factors/",
                 f"/mappings/{aid}/override", f"/mappings/audit?activity_id={aid}"):
        assert said in detail, (said, detail)
    ctx = dict(r.json()["error"]["context"])
    assert ctx.pop("message") == detail
    assert ctx == {"activity_id": aid, "mapping_status": "needs_review",
                   "mapping_basis": "pact_footprint_withdrawn",
                   "suggested_factor_id": None}, ctx


@pytest.mark.parametrize("released", [True, False], ids=["released", "control_auto"])
def test_an_override_replaces_the_reason_a_released_line_was_queued(env, released):
    """The basis said why the line was queued. Overridden, a person chose the factor, and
    the line, its journal entry and the run's data quality say so: no basis (an explicit
    decision, scored 2), not "pact_footprint_withdrawn". Control: an override of a line
    the engine matched keeps the basis it matched on, as every override did before."""
    c, hdr = env["client"], env["hdr"]
    if released:
        aid, _, industry = _released(env)
    else:
        aid = _purchase(env)
        with env["Session"]() as db:
            industry = db.get(ActivityRecord, aid).factor_id
    basis_before = _activity_row(env, aid)["basis"]
    r = c.post(f"/mappings/{aid}/override", headers=hdr, params={"factor_id": industry})
    assert r.status_code == 200, r.text
    row = _activity_row(env, aid)
    expected = None if released else basis_before
    assert basis_before == ("pact_footprint_withdrawn" if released else "category_only")
    assert (row["factor_id"], row["status"], row["basis"]) == (
        industry, "overridden", expected), row
    with env["Session"]() as db:
        last = db.query(MappingAuditEvent).filter(
            MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id.desc()).first()
        assert (last.action, last.basis) == ("overridden", expected)
    run = _run(env)
    assert run["total_co2e"] == pytest.approx(150.0)
    assert aid not in [q["activity_id"] for q in
                       c.get("/mappings/review", headers=hdr).json()["activities"]]
