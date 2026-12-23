"""What an own crosswalk accepts at its boundary, after a second review of the first fixes.

An adversarial verifier reproduced, by execution:
  * A hop whose text held a NUL (PostgreSQL) or half of a surrogate pair (any database)
    passed the hop check, failed in the database driver, and, once stored, still failed
    every calculation run of the organisation with a 500.
  * A whitespace-only pinned table_version silently became unpinned, and the same stored
    chains froze different verdicts under the unchanged stamp xw-v3.
  * A platform table stored with a padded version, as platform registration once stored
    it, could no longer be pinned at all.
  * Notes and retirement reasons in Persian, Hindi, Hebrew or Arabic, or holding a soft
    hyphen or an emoji sequence, were refused; so were names written that way.
  * POST /crosswalks/own answered a malformed body before the credential: 422, not 401.

Each test drives the real app over HTTP and FAILS by assertion on the tree before these
fixes. Hop text the database cannot store is sent as JSON's own escapes, so no client
library has to encode it.
"""
import json

import pytest

from app.models import (ActivityRecord, Crosswalk, CrosswalkMapping, EmissionFactor,
                        EmissionLineItem)
from tests.test_crosswalk_propagation import _activity
from tests.test_tenant_crosswalks import (  # noqa: F401  (env is a fixture)
    COA, UNSPSC, _add, _register, env)

GOOD = {"from_scheme": COA, "from_code": "6100", "to_scheme": UNSPSC}
CODES = {"from_scheme": COA, "to_scheme": UNSPSC, "table_version": "fy27"}
JSON = {"Content-Type": "application/json"}


def _ctx(r) -> dict:
    return (r.json().get("error") or {}).get("context") or {}


def _table(e, version="fy27"):
    xw = _register(e, e.preparer, version=version)["id"]
    _add(e, e.preparer, xw, [{"from_code": "6100", "to_code": "U1"}])
    return xw


def _new_activity(e, chain=None):
    f = e.db.query(EmissionFactor).filter(EmissionFactor.subcategory == "base").first()
    return _activity(e.db, e.a, f, chain=chain).id


def _declared(e):
    """(id, stored chain, who declared it) for every activity of organisation A."""
    s = e.Session()
    try:
        return sorted((a.id, a.crosswalk_chain, a.crosswalk_chain_actor) for a in s.query(
            ActivityRecord).filter(ActivityRecord.organisation_id == e.a.id))
    finally:
        s.close()


def _frozen(e, run_id, aid):
    s = e.Session()
    try:
        return json.loads(s.query(EmissionLineItem).filter(
            EmissionLineItem.run_id == run_id,
            EmissionLineItem.activity_id == aid).one().details)["crosswalk"]
    finally:
        s.close()


def _post(e, path, hdr, body, **params):
    """POST `body` as JSON text with \\u escapes, so a lone surrogate reaches the server."""
    return e.c.post(path, headers={**hdr, **JSON}, params=params,
                    content=json.dumps(body).encode())


def _store(e, aid, chain):
    """A chain as an earlier release stored it, written past today's checks."""
    s = e.Session()
    s.get(ActivityRecord, aid).crosswalk_chain = json.dumps(chain)
    s.commit()
    s.close()


# --- hop text the database cannot store -------------------------------------------------

UNSTORABLE = {
    "a NUL in from_code": ("from_code", "61\x0000"),
    "a surrogate in from_code": ("from_code", "61\ud80000"),
    "a NUL in from_scheme": ("from_scheme", COA + "\x00"),
    "a surrogate in from_scheme": ("from_scheme", "X\ud800"),
    "a surrogate in to_scheme": ("to_scheme", UNSPSC + "\udfff"),
    "a NUL in table_version": ("table_version", "fy\x0027"),
    "a surrogate in table_version": ("table_version", "fy27\ud800"),
    "a NUL in factor_source": ("factor_source", "EPA\x00"),
    "a surrogate in factor_source": ("factor_source", "EPA\udc00"),
}


@pytest.mark.parametrize("case", list(UNSTORABLE))
def test_hop_text_the_database_cannot_store_is_refused_naming_it(env, case):
    key, value = UNSTORABLE[case]
    _table(env)
    aid = _new_activity(env)
    before = _declared(env)
    for path, extra in (("/activities/crosswalk_chain", {"activity_ids": str(aid)}),
                        ("/crosswalks/chain", {})):
        r = _post(env, path, env.preparer, [GOOD, {**GOOD, key: value}], **extra)
        assert r.status_code == 400, (case, path, r.status_code, r.text[:300])
        assert [(b.get("index"), b.get("key")) for b in _ctx(r).get("bad_hops", [])] \
            == [(1, key)], r.text[:300]
    assert _declared(env) == before
    assert env.c.post("/calculate/run", headers=env.hdr_a).status_code == 200


@pytest.mark.parametrize("case", list(UNSTORABLE))
def test_a_stored_hop_the_database_cannot_store_is_reported_and_the_run_completes(env,
                                                                                  case):
    """Declaration answered 500 for these but STORED them first, so they exist."""
    key, value = UNSTORABLE[case]
    _table(env)
    good, bad = _new_activity(env, chain=[GOOD]), _new_activity(env)
    _store(env, bad, [{**GOOD, key: value}])
    run = env.c.post("/calculate/run", headers=env.hdr_a)
    assert run.status_code == 200, (case, run.text[:300])
    frozen = _frozen(env, run.json()["run"]["id"], bad)
    assert (frozen.get("declared"), frozen.get("quantifiable")) == (True, False)
    reason = frozen.get("reason") or ""
    assert "index 0" in reason and key in reason and "cannot store" in reason, reason
    assert _frozen(env, run.json()["run"]["id"], good).get("quantifiable") is True


@pytest.mark.parametrize("key", ["from_code", "table_version"])
def test_the_single_hop_lookup_checks_its_hop_as_a_chain_does(env, key):
    """A NUL arrives in a query string as %00."""
    _table(env)
    params = {**GOOD, "table_version": "fy27"}
    r = env.c.get("/crosswalks/resolve", headers=env.hdr_a,
                  params={**params, key: params[key][:2] + "\x00" + params[key][2:]})
    assert r.status_code == 400, r.text[:300]
    assert [(b.get("index"), b.get("key")) for b in _ctx(r).get("bad_hops", [])] == \
        [(0, key)]
    # The control: the same lookup without the NUL resolves.
    r = env.c.get("/crosswalks/resolve", headers=env.hdr_a, params=params)
    assert r.status_code == 200 and r.json()["resolved"] is True, r.text[:300]


def test_platform_registration_refuses_text_the_database_cannot_store(env):
    r = env.c.post("/crosswalks", headers=env.admin, params={
        "from_scheme": "UNSPSC", "to_scheme": "CPC", "source": "oper\x00ator",
        "table_version": "2.1"})
    assert r.status_code == 400 and "U+0000" in r.json()["detail"], r.text[:300]
    assert env.db.query(Crosswalk).count() == 0


# --- a blank pin names no table ----------------------------------------------------------

@pytest.mark.parametrize("pin", ["   ", ""])
def test_a_blank_pin_is_refused_not_read_as_unpinned(env, pin):
    """Read as unpinned, it was answered by whichever version is newest: a table the
    preparer never named. Null or no table_version is the unpinned hop."""
    _table(env)
    aid = _new_activity(env)
    before = _declared(env)
    blank = {**GOOD, "table_version": pin}
    r = env.c.post("/activities/crosswalk_chain", headers=env.preparer,
                   params={"activity_ids": str(aid)}, json=[blank])
    assert r.status_code == 400, r.text[:300]
    assert [(b.get("index"), b.get("key")) for b in _ctx(r).get("bad_hops", [])] == \
        [(0, "table_version")]
    assert _declared(env) == before
    assert env.c.post("/crosswalks/chain", headers=env.hdr_a, json=[blank]).status_code \
        == 400
    assert env.c.get("/crosswalks/resolve", headers=env.hdr_a,
                     params={**GOOD, "table_version": pin}).status_code == 400
    # The control: a null pin is the unpinned hop, and is declared.
    r = env.c.post("/activities/crosswalk_chain", headers=env.preparer,
                   params={"activity_ids": str(aid)}, json=[{**GOOD, "table_version": None}])
    assert r.status_code == 200 and r.json()["chain"]["quantifiable"] is True, r.text[:300]


def test_a_stored_blank_pin_cannot_say_which_table_answers(env):
    _table(env)
    aid = _new_activity(env, chain=[{**GOOD, "table_version": "   "}])
    run = env.c.post("/calculate/run", headers=env.hdr_a)
    assert run.status_code == 200
    frozen = _frozen(env, run.json()["run"]["id"], aid)
    assert frozen.get("quantifiable") is False
    assert "table_version is blank" in (frozen.get("reason") or ""), frozen


# --- the same stored chain, a new verdict, a new stamp ----------------------------------

def test_a_verdict_that_changed_for_the_same_stored_chain_carries_a_new_stamp(env):
    """Under xw-v3 the pin ' fy27 ' froze unresolved; it now resolves, so the verdict may
    not carry xw-v3. A malformed hop's verdict carries the stamp as every verdict does."""
    xw = _table(env)
    padded = _new_activity(env, chain=[{**GOOD, "table_version": " fy27 "}])
    bad = _new_activity(env, chain=[{k: v for k, v in GOOD.items() if k != "to_scheme"}])
    run_id = env.c.post("/calculate/run", headers=env.hdr_a).json()["run"]["id"]
    resolved = _frozen(env, run_id, padded)
    assert resolved.get("quantifiable") is True
    assert resolved["hops"][0].get("table_id") == xw
    assert resolved.get("version") not in (None, "xw-v3"), resolved.get("version")
    assert _frozen(env, run_id, bad).get("version") == resolved.get("version")


# --- a platform version stored padded is still pinned -----------------------------------

def test_a_platform_table_stored_with_a_padded_version_is_still_pinned(env):
    """Platform registration stored ' 2.1 ' as sent until it stripped the version."""
    s = env.Session()
    legacy = Crosswalk(from_scheme="UNSPSC", to_scheme="CPC", source="operator",
                       table_version=" 2.1 ", uncitable=False)
    s.add(legacy)
    s.commit()
    s.add(CrosswalkMapping(crosswalk_id=legacy.id, from_code="44121600", to_code="C1",
                           partial=False))
    s.commit()
    lid = legacy.id
    s.close()
    hop = {"from_scheme": "UNSPSC", "from_code": "44121600", "to_scheme": "CPC"}
    for pin in (" 2.1 ", "2.1"):
        r = env.c.get("/crosswalks/resolve", headers=env.hdr_a,
                      params={**hop, "table_version": pin}).json()
        assert (r.get("resolved"), r.get("table_id")) == (True, lid), (pin, r)
    # Registering the version again is the same table, not a second, empty, newer one
    # that every unpinned hop would then resolve against.
    r = env.c.post("/crosswalks", headers=env.admin, params={
        "from_scheme": "UNSPSC", "to_scheme": "CPC", "source": "operator",
        "table_version": "2.1"})
    assert r.status_code == 200 and r.json().get("id") == lid, r.text[:300]
    assert env.db.query(Crosswalk).filter(Crosswalk.to_scheme == "CPC").count() == 1
    # A version registered now is stored stripped.
    r = env.c.post("/crosswalks", headers=env.admin, params={
        "from_scheme": "UNSPSC", "to_scheme": "CPC", "source": "operator",
        "table_version": " 2.2 "})
    assert r.status_code == 200 and r.json().get("table_version") == "2.2", r.text[:300]


# --- prose and names in any script ------------------------------------------------------

WRITTEN = {
    "Persian, with a zero-width non-joiner": "به جز می\u200cخواهم",
    "Hindi, with a zero-width joiner": "\u0915\u094d\u200d\u0937 \u0915\u0947 \u0905\u0932\u093e\u0935\u093e",
    "Hebrew, with a right-to-left mark": "\u05de\u05dc\u05d1\u05d3 \u05db\u05e8\u05d5\u05d1 (2027)\u200f.",
    "Arabic, with an Arabic letter mark": "\u0628\u0627\u0633\u062a\u062b\u0646\u0627\u0621 \u061c(\u0663)",
    "Khmer, words split by zero-width spaces": "\u178f\u17b6\u179a\u17b6\u1784\u200b\u1781\u17bb\u179f",
    "a soft hyphen pasted from a document": "except kale and man\u00adgold",
    "an emoji sequence": "reviewed by \U0001F469\u200d\U0001F4BB",
    "a flag written with tag characters": "Scotland \U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F",
}
# What text a person writes never needs: each changes what is shown, or is not text.
NOT_TEXT = {"a right-to-left override": "\u202e", "a left-to-right isolate": "\u2066",
            "a NUL": "\x00", "a line separator": "\u2028", "an escape": "\x1b"}


@pytest.mark.parametrize("case", list(WRITTEN))
def test_notes_and_reasons_are_taken_in_any_script(env, case):
    text = WRITTEN[case]
    xw = _register(env, env.preparer)["id"]
    r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.preparer,
                   json=[{"from_code": "6100", "to_code": "U1", "note": text}])
    assert r.status_code == 200, (case, r.text[:300])
    stored = env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["mappings"]
    assert [m["note"] for m in stored] == [text]
    r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.preparer,
                   json={"reason": text})
    assert r.status_code == 200, (case, r.text[:300])
    assert r.json()["crosswalk"].get("retirement_reason") == text


@pytest.mark.parametrize("case", list(NOT_TEXT))
def test_the_control_what_is_not_text_is_still_refused_in_prose(env, case):
    """The same accepted note and reason with one character added."""
    text = WRITTEN["Persian, with a zero-width non-joiner"]
    bad = text[:3] + NOT_TEXT[case] + text[3:]
    xw = _register(env, env.preparer)["id"]
    r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.preparer,
                   json=[{"from_code": "6100", "to_code": "U1", "note": bad}])
    assert r.status_code == 400, (case, r.text[:300])
    r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.preparer,
                   json={"reason": bad})
    assert r.status_code == 400, (case, r.text[:300])


@pytest.mark.parametrize("field,value", [
    ("source", "\u062a\u06cc\u0645 \u062d\u0633\u0627\u0628\u062f\u0627\u0631\u06cc "
               "\u0645\u062d\u0645\u062f\u06cc\u200c\u0646\u0698\u0627\u062f"),
    ("source", "Grand livre\u00a0: \u00e9quipe comptable"),
    ("licence", "usage interne\u202fseulement"),
])
def test_a_name_or_licence_is_taken_as_written(env, field, value):
    r = env.c.post("/crosswalks/own", headers=env.preparer, params=CODES,
                   json={"source": "our ledger", field: value})
    assert r.status_code == 200 and r.json().get(field) == value, r.text[:300]


@pytest.mark.parametrize("field,value", [
    ("source", "our ledger\u202e"), ("licence", "internal\ninternal"),
    ("table_version", "fy\u200c27"), ("url", "https://x.test/g\u00a0l"),
])
def test_the_control_a_label_is_one_line_and_a_code_prints_as_itself(env, field, value):
    params, body = dict(CODES), {"source": "our ledger"}
    (params if field == "table_version" else body)[field] = value
    r = env.c.post("/crosswalks/own", headers=env.preparer, params=params, json=body)
    assert r.status_code == 400, r.text[:300]
    assert env.c.get("/crosswalks/own", headers=env.hdr_a).json().get("items") == []


# --- the credential is checked before the body ------------------------------------------

def _routes(e):
    xw = _table(e)
    return [("/crosswalks/own", CODES), (f"/crosswalks/own/{xw}/retire", {})]


@pytest.mark.parametrize("who,status", [(None, 401), ("wrong", 401), ("reader", 403),
                                        ("auditor", 403), ("preparer", 422)])
def test_a_malformed_body_is_answered_after_the_credential(env, who, status):
    """Every credential failure is 401, and a credential that may not write is 403,
    whatever else is wrong. Only a writer learns the body is malformed."""
    hdr = {None: {}, "wrong": {"X-API-Key": "nope"}, "reader": env.reader,
           "auditor": env.auditor, "preparer": env.preparer}[who]
    for path, params in _routes(env):
        r = env.c.post(path, headers={**hdr, **JSON}, params=params, content=b"{")
        assert r.status_code == status, (path, who, r.status_code, r.text[:200])
    listed = env.c.get("/crosswalks/own", headers=env.hdr_a).json()["items"]
    assert [t.get("retired_at") for t in listed] == [None]
