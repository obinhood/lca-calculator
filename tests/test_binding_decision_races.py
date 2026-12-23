"""A reviewer's binding decision is made on the line as it is, never over one it did not see.

approve and override each read the line, decide, then write. A decision committed in
between was one the writer never saw: written over it, an approval undid a person's
committed override and left an approved row carrying that override's basis, scored as the
override while its journal said 'approved' on the suggestion's basis. Each now reads the
line under the lock its write takes (main._get_own_activity(to_decide=True)), so a second
decision, or an upload whose pass re-proposes the line, sent meanwhile waits for the first
and then decides on the line as the first left it: each transition in the journal starts
where the one before it ended.

Forced as tests/test_automap_writers.py forces a person's decision against a pass: just
before the request under test writes, the competing one starts on another thread, on a
file database where every session is its own connection, and the first holds until the
second has asked for the organisation's lock and, for a second, not been given it. Each
case is paired with its control, which differs in the cause alone: nothing is sent inside
the window.
"""
import threading
from contextlib import contextmanager

import pytest

from app import database
from tests.migrated_api_util import api_on, migrated_schema
from tests.test_pact_withdrawn_concurrency import before_first

ROW_FR = "2025-01-15,electricity,,Paris office,1000,kWh,FR\n"
GB = ("electricity", "", "kWh", 0.2, "GB", 2024, "AR6", "average_data", "generation")
FR_HEAT = ("heat", "", "kWh", 0.05, "FR", 2024, "AR6", "average_data", "combustion")


@pytest.fixture(scope="module")
def migrated_head(tmp_path_factory):
    return migrated_schema(tmp_path_factory.mktemp("binding_decision_races"))


@pytest.fixture
def api(migrated_head, tmp_path):
    yield from api_on(migrated_head, tmp_path)


def _queued(api):
    """An FR line awaiting review on the GB factor (category only), and another factor a
    reviewer may bind instead."""
    api.load_factors([GB, FR_HEAT])
    hdr = api.org("Race")
    api.upload(hdr, ROW_FR)
    (q,) = api.c.get("/mappings/review", headers=hdr).json()["activities"]
    assert q["mapping_basis"] == "category_only"
    return hdr, q["activity_id"], q["suggested_factor"]["id"], api.factor_id("FR", "heat")


def _approve(api, hdr, aid):
    return api.c.post(f"/mappings/{aid}/approve", headers=hdr)


def _override(api, hdr, aid, factor_id):
    return api.c.post(f"/mappings/{aid}/override", headers=hdr,
                      params={"factor_id": factor_id})


def _row(api, aid):
    from app.models import ActivityRecord
    with api.Session() as s:
        a = s.get(ActivityRecord, aid)
        return a.factor_id, a.mapping_status, a.mapping_basis


def _journal(api, hdr, aid):
    r = api.c.get("/mappings/audit", headers=hdr, params={"activity_id": aid})
    assert r.status_code == 200, r.text
    return [(e["action"], e["to_factor_id"], e["basis"]) for e in r.json()["events"]]


def _scored(api, hdr):
    """(factor id, technological indicator) of the line a run now freezes."""
    (line,) = api.lines(hdr, api.run(hdr))
    return line["detail"]["factor_id"], line["detail"]["data_quality"]["indicators"][
        "technological"]


def _a_chain(events):
    """Each transition starts where the one before it left the line: none is made twice."""
    return all(nxt[1:3] == (prev[3], prev[4]) for prev, nxt in zip(events, events[1:]))


def _events(api, aid):
    from app.models import MappingAuditEvent
    with api.Session() as s:
        return [(e.action, e.from_factor_id, e.from_status, e.to_factor_id, e.to_status)
                for e in s.query(MappingAuditEvent).filter(
                    MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id)]


@contextmanager
def _meanwhile(api, monkeypatch, competing):
    """Just before the first UPDATE of activities the request under test sends (its
    decision's write), start `competing` on another thread, and hold the request until
    `competing` has asked for the organisation's lock and, for a second, not been given it.
    Yields {"fired": bool, "waited": bool}; on leaving, joins `competing` and adds
    "result", what it returned."""
    real, here, took, out, seen = (database.lock_organisation, threading.Event(),
                                   threading.Event(), [], {"fired": False})

    def lock(session, organisation_id):
        here.set()
        real(session, organisation_id)
        took.set()

    def start():
        monkeypatch.setattr(database, "lock_organisation", lock)
        worker = threading.Thread(target=lambda: out.append(competing()), daemon=True)
        worker.start()
        assert here.wait(30), "the competing request never asked for the organisation's lock"
        seen["waited"] = not took.wait(1.0)
        if not seen["waited"]:
            worker.join(30)     # nothing held it back: it lands inside the window
        seen["fired"], seen["worker"] = True, worker
        return True

    with before_first(api.Session.kw["bind"], "UPDATE ACTIVITIES", start):
        yield seen
    if seen["fired"]:
        seen["worker"].join(60)
        assert not seen["worker"].is_alive(), "the competing request never finished"
        seen["result"] = out[0] if out else None


@pytest.mark.parametrize("raced", [True, False], ids=["override_inside", "control"])
def test_an_override_sent_while_an_approval_writes_waits_and_then_overrides_it(
        api, monkeypatch, raced):
    hdr, aid, gb, heat = _queued(api)
    if not raced:
        assert _approve(api, hdr, aid).status_code == 200
        assert _row(api, aid) == (gb, "approved", "category_only")
        assert [e[0] for e in _journal(api, hdr, aid)] == ["suggested", "approved"]
        assert _scored(api, hdr) == (gb, 5)                 # category only
        return
    with _meanwhile(api, monkeypatch, lambda: _override(api, hdr, aid, heat)) as seen:
        r = _approve(api, hdr, aid)
    assert seen["fired"], "the override never started inside the approval"
    assert seen["waited"], "an override wrote while the approval decided"
    assert r.status_code == 200, r.text
    assert seen["result"].status_code == 200, seen["result"].text
    # The approval landed, then the override on the approved line: both journalled, each
    # from the state the other left, and the line scored as the person's choice.
    events = _events(api, aid)
    assert [e[0] for e in events] == ["suggested", "approved", "overridden"], events
    assert _a_chain(events), events
    assert _row(api, aid) == (heat, "overridden", "rejected:category_only")
    assert _scored(api, hdr) == (heat, 2)                   # a person chose it


FR_RENEWABLE = ("electricity", "renewable", "kWh", 0.03, "FR", 2024, "AR6", "average_data",
                "generation")


@pytest.mark.parametrize("raced", [True, False], ids=["reproposed_inside", "control"])
def test_an_upload_sent_while_an_approval_writes_waits_and_leaves_the_approval(
        api, monkeypatch, raced):
    """An upload re-proposes every queued line. Re-proposed between the approval's read
    and its write, the row named another factor (an FR electricity factor: category and
    geography, technological 4) and that factor's basis, and an approval written over it
    bound the GB factor it read under the FR factor's basis, scoring a category-only match
    (technological 5) as the closer one. The upload now waits for the approval, and its
    pass finds the line decided. Control: the upload first, then the approval."""
    hdr, aid, gb, heat = _queued(api)
    api.load_factors([FR_RENEWABLE], version="2")

    def repropose():
        api.upload(hdr, "2025-02-15,electricity,,Lyon office,500,kWh,FR\n")
        return _row(api, aid)

    if not raced:
        assert repropose() == (None, "needs_review", "category_geo")
        assert _approve(api, hdr, aid).status_code == 200
        fr = api.factor_id("FR")
        assert _row(api, aid) == (fr, "approved", "category_geo")
        assert _scored(api, hdr) == (fr, 4)
        return
    with _meanwhile(api, monkeypatch, repropose) as seen:
        r = _approve(api, hdr, aid)
    assert seen["fired"], "the upload never started inside the approval"
    assert seen["waited"], "an upload's pass wrote while the approval decided"
    assert r.status_code == 200, r.text
    # The pass found the line approved and left it: the GB factor on its own basis.
    assert seen["result"] == (gb, "approved", "category_only"), seen["result"]
    events = _events(api, aid)
    assert [e[0] for e in events] == ["suggested", "approved"], events
    assert _a_chain(events), events
    assert _scored(api, hdr) == (gb, 5)


@pytest.mark.parametrize("raced", [True, False], ids=["approval_inside", "control"])
def test_an_approval_sent_while_an_override_writes_waits_and_finds_nothing_to_approve(
        api, monkeypatch, raced):
    """The mirror: written over the override, the approval's journal entry named a
    transition from a state (awaiting review, no factor) the line had already left. It
    now waits, reads the line overridden, and is refused as not awaiting review."""
    hdr, aid, gb, heat = _queued(api)
    if not raced:
        assert _override(api, hdr, aid, heat).status_code == 200
        assert _row(api, aid)[:2] == (heat, "overridden")
        assert [e[0] for e in _journal(api, hdr, aid)] == ["suggested", "overridden"]
        return
    with _meanwhile(api, monkeypatch, lambda: _approve(api, hdr, aid)) as seen:
        r = _override(api, hdr, aid, heat)
    assert seen["fired"], "the approval never started inside the override"
    assert seen["waited"], "an approval wrote while the override decided"
    assert r.status_code == 200, r.text
    refused = seen["result"]
    assert refused.status_code == 400, (refused.status_code, refused.text)
    assert "not awaiting review" in refused.text, refused.text
    assert _row(api, aid) == (heat, "overridden", "rejected:category_only")
    events = _events(api, aid)
    assert [e[0] for e in events] == ["suggested", "overridden"], events
    assert _a_chain(events), events
    assert _scored(api, hdr) == (heat, 2)
