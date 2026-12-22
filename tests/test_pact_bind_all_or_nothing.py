"""Binding activities to a supplier's PACT footprint is all or nothing.

`POST /pact/factors/{id}/bind` records, per activity, the buyer's assertion that this
purchase IS that supplier's product — a reviewer decision the evidence pack counts. It
parsed `activity_ids` with a bare int(), so a typo bound the wrong purchase ("1_0" bound
activity 10, "+5" activity 5, a full-width "１" activity 1) and an id past the column's
range was a 500. And it bound a partial set: the ids it could bind under a 200, the rest
listed as skipped, so a caller reading the status believed the decision was made.

Now it goes through the guard every other explicit `activity_ids` uses (#132): 400 for
anything but decimal integers, 404 when one is not this organisation's (the same for
another tenant's id and one that exists nowhere), and 400 naming each activity whose
unit cannot convert to the footprint's. In every refusal nothing is bound and nothing
is journalled.
"""
import pytest

from app.models import ActivityRecord, MappingAuditEvent, Organisation
from app.services.pact_factor import materialise
from tests.meter_register_util import api
from tests.test_pact_factor import _activity, _held


@pytest.fixture
def env():
    yield from api()


@pytest.fixture
def setup(env):
    """Two kg purchases, one in kWh, another tenant's purchase, and a kg footprint."""
    with env["Session"]() as db:
        org = db.get(Organisation, env["org_id"])
        other = Organisation(name="Other")
        db.add(other); db.commit(); db.refresh(other)
        a, b = _activity(db, org), _activity(db, org)
        kwh = _activity(db, org, unit="kWh")
        theirs = _activity(db, other)
        fid = materialise(db, _held(db, org))["factor_id"]
        return {"a": a.id, "b": b.id, "kwh": kwh.id, "theirs": theirs.id, "fid": fid}


def _bind(env, fid, ids):
    return env["client"].post(f"/pact/factors/{fid}/bind", headers=env["hdr"],
                              params={"activity_ids": ids})


def _state(env, fid):
    """(activities on the footprint, pact_bound journal entries)."""
    with env["Session"]() as db:
        on = sorted(i for (i,) in db.query(ActivityRecord.id).filter(
            ActivityRecord.factor_id == fid))
        journal = sorted(i for (i,) in db.query(MappingAuditEvent.activity_id).filter(
            MappingAuditEvent.action == "pact_bound"))
        return on, journal


@pytest.mark.parametrize("sent", ["1_0", "+1", "\uff11", "99999999999999999999", " , ",
                                  "1,x", "1;2", "-1"])
def test_anything_but_decimal_ids_is_refused_and_nothing_is_bound(env, setup, sent):
    r = _bind(env, setup["fid"], sent)
    assert r.status_code == 400, (sent, r.status_code, r.text)
    assert _state(env, setup["fid"]) == ([], [])


@pytest.mark.parametrize("extra", ["theirs", "missing"])
def test_one_id_not_this_organisations_refuses_the_whole_bind(env, setup, extra):
    other = setup["theirs"] if extra == "theirs" else 999999
    r = _bind(env, setup["fid"], f"{setup['a']},{other}")
    assert r.status_code == 404, r.text
    body = r.json()
    assert body["error"]["context"]["activity_ids"] == [other]
    assert body["detail"] == (f"activity not found for this organisation: [{other}] — "
                              f"nothing was updated")       # the same for both: no oracle
    assert _state(env, setup["fid"]) == ([], [])


def test_one_unit_that_cannot_convert_refuses_the_whole_bind_and_names_it(env, setup):
    r = _bind(env, setup["fid"], f"{setup['a']},{setup['kwh']},{setup['b']}")
    assert r.status_code == 400, r.text
    body = r.json()
    ctx = body["error"]["context"]
    assert ctx["not_bound"] == 1
    assert [s["activity_id"] for s in ctx["skipped"]] == [setup["kwh"]]
    assert "unit 'kWh' cannot convert to the footprint's 'kg'" in ctx["skipped"][0]["reason"]
    assert body["detail"].startswith("nothing was bound: 1 of the 3 activities named")
    assert _state(env, setup["fid"]) == ([], [])       # a and b untouched, unjournalled


def test_a_bind_that_can_be_made_is_made_once_per_activity(env, setup):
    r = _bind(env, setup["fid"], f"{setup['b']},{setup['a']},{setup['a']}")
    assert r.status_code == 200, r.text
    assert r.json()["bound"] == 2 and r.json()["skipped"] == []
    on, journal = _state(env, setup["fid"])
    assert on == journal == sorted([setup["a"], setup["b"]])   # a named twice, bound once


def test_a_factor_that_is_not_a_pact_factor_is_still_a_404(env, setup):
    with env["Session"]() as db:
        plain = db.get(ActivityRecord, setup["a"]).factor_id
    r = _bind(env, plain, str(setup["a"]))
    assert r.status_code == 404 and "not a materialised PACT factor" in r.text
    assert _state(env, setup["fid"]) == ([], [])
