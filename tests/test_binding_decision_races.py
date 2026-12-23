"""A reviewer's binding decision is written onto the state it was made against.

approve and override each read the line, decide, then write. A decision committed in
between is one the writer never saw. Written over it, an approval undid a person's
committed override and left an approved row carrying that override's basis, scored as the
override while its journal said 'approved' on the suggestion's basis. Each write now names
the binding it read and is refused (409) when the line moved, as the PACT release's is.

Forced as tests/test_pact_withdrawn_concurrency.py forces its interleavings: a statement
hook runs the competing request just before the first one writes, on a file database
where every session is its own connection. Each case is paired with its control, which
differs in the cause alone: nothing commits inside the window.
"""
import pytest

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


def _refused_as_moved(r, aid):
    assert r.status_code == 409, (r.status_code, r.text)
    assert "was not written" in r.json()["detail"], r.text
    assert f"/mappings/audit?activity_id={aid}" in r.json()["detail"], r.text
    assert r.json()["error"]["context"]["activity_id"] == aid, r.text


@pytest.mark.parametrize("raced", [True, False], ids=["override_inside", "control"])
def test_an_approval_is_refused_when_an_override_committed_after_it_looked(api, raced):
    hdr, aid, gb, heat = _queued(api)
    engine = api.Session.kw["bind"]
    if not raced:
        assert _approve(api, hdr, aid).status_code == 200
        assert _row(api, aid) == (gb, "approved", "category_only")
        assert [e[0] for e in _journal(api, hdr, aid)] == ["suggested", "approved"]
        assert _scored(api, hdr) == (gb, 5)                 # category only
        return
    with before_first(engine, "UPDATE ACTIVITIES",
                      lambda: _override(api, hdr, aid, heat)) as fired:
        r = _approve(api, hdr, aid)
    assert fired and fired[0].status_code == 200, "the override never ran"
    _refused_as_moved(r, aid)
    # The person's override stands, and the journal says only what happened.
    assert _row(api, aid)[:2] == (heat, "overridden")
    assert [e[:2] for e in _journal(api, hdr, aid)] == [("suggested", None),
                                                        ("overridden", heat)]
    assert _scored(api, hdr) == (heat, 2)                   # a person chose it


FR_RENEWABLE = ("electricity", "renewable", "kWh", 0.03, "FR", 2024, "AR6", "average_data",
                "generation")


@pytest.mark.parametrize("raced", [True, False], ids=["reproposed_inside", "control"])
def test_an_approval_is_refused_when_the_suggestion_was_reproposed_after_it_looked(api,
                                                                                    raced):
    """An upload re-proposes every queued line. Re-proposed in between, the row names
    another factor (an FR electricity factor: category and geography, technological 4)
    and that factor's basis; an approval written over it bound the GB factor it read
    under the FR factor's basis, scoring a category-only match (technological 5) as the
    closer one. The factor_id never moved, so the write must name the suggestion too."""
    hdr, aid, gb, heat = _queued(api)
    engine = api.Session.kw["bind"]

    def repropose():
        api.load_factors([FR_RENEWABLE], version="2")
        api.upload(hdr, "2025-02-15,electricity,,Lyon office,500,kWh,FR\n")
        return _row(api, aid)

    if not raced:
        assert repropose() == (None, "needs_review", "category_geo")
        assert _approve(api, hdr, aid).status_code == 200
        fr = api.factor_id("FR")
        assert _row(api, aid) == (fr, "approved", "category_geo")
        assert _scored(api, hdr) == (fr, 4)
        return
    with before_first(engine, "UPDATE ACTIVITIES", repropose) as fired:
        r = _approve(api, hdr, aid)
    assert fired and fired[0] == (None, "needs_review", "category_geo"), fired
    _refused_as_moved(r, aid)
    assert _row(api, aid) == (None, "needs_review", "category_geo")
    assert [e[0] for e in _journal(api, hdr, aid)] == ["suggested"]


@pytest.mark.parametrize("raced", [True, False], ids=["approval_inside", "control"])
def test_an_override_is_refused_when_an_approval_committed_after_it_looked(api, raced):
    """The mirror: written over the approval, the override's journal entry named a
    transition from a state (awaiting review, no factor) the line had already left."""
    hdr, aid, gb, heat = _queued(api)
    engine = api.Session.kw["bind"]
    if not raced:
        assert _override(api, hdr, aid, heat).status_code == 200
        assert _row(api, aid)[:2] == (heat, "overridden")
        assert [e[0] for e in _journal(api, hdr, aid)] == ["suggested", "overridden"]
        return
    with before_first(engine, "UPDATE ACTIVITIES",
                      lambda: _approve(api, hdr, aid)) as fired:
        r = _override(api, hdr, aid, heat)
    assert fired and fired[0].status_code == 200, "the approval never ran"
    _refused_as_moved(r, aid)
    assert _row(api, aid) == (gb, "approved", "category_only")
    assert [e[:2] for e in _journal(api, hdr, aid)] == [("suggested", None),
                                                        ("approved", gb)]
    assert _scored(api, hdr) == (gb, 5)
