"""A hop key the resolver does not read is refused when a chain is declared or previewed.

Reproduced on 9671389: POST /activities/crosswalk_chain answered 200 to a hop pinned as
"tableVersion": "fy26". The resolver reads `table_version` alone, so the hop was stored
with the misspelt key and resolved UNPINNED, by the organisation's newest version (fy27),
a table the preparer never named; the preview, POST /crosswalks/chain, gave the same
unpinned answer. The row endpoint already refused an unknown row key for the same reason
(a misspelt `partial` turned a qualified row into a clean one).

A declared or previewed hop with a key outside from_scheme, from_code, to_scheme,
table_version and factor_source is now 400, naming the hop's index, the key and the keys a
hop carries, and nothing is declared. A chain STORED with such a key before this is still
read exactly as it was: its lines keep resolving it, unpinned, under the same stamp.

Each test drives the real app over HTTP and fails by assertion on the tree before the fix.
"""
import json

import pytest

from app.models import ActivityRecord
from app.services.crosswalk import CROSSWALK_VERSION
from tests.test_crosswalk_input_boundaries import _frozen, _new_activity, _store
from tests.test_tenant_crosswalks import (  # noqa: F401  (env is a fixture)
    COA, UNSPSC, _add, _register, env)

GOOD = {"from_scheme": COA, "from_code": "6100", "to_scheme": UNSPSC}
ACCEPTED = ("from_scheme", "from_code", "to_scheme", "table_version", "factor_source")
JSON = {"Content-Type": "application/json"}


def _ctx(r) -> dict:
    return (r.json().get("error") or {}).get("context") or {}


def _two_versions(e):
    """fy26 maps 6100 to U1 and fy27, the newest, to U2: a pin decides which answers."""
    for version, to in (("fy26", "U1"), ("fy27", "U2")):
        xw = _register(e, e.preparer, version=version)["id"]
        _add(e, e.preparer, xw, [{"from_code": "6100", "to_code": to}])


def _declared(e):
    """(stored chain, who declared it) for every activity of organisation A."""
    s = e.Session()
    try:
        return sorted((a.id, a.crosswalk_chain, a.crosswalk_chain_actor) for a in s.query(
            ActivityRecord).filter(ActivityRecord.organisation_id == e.a.id))
    finally:
        s.close()


def _declare(e, aid, chain):
    return e.c.post("/activities/crosswalk_chain", headers={**e.preparer, **JSON},
                    params={"activity_ids": str(aid)}, content=json.dumps(chain).encode())


def _preview(e, chain):
    return e.c.post("/crosswalks/chain", headers={**e.hdr_a, **JSON},
                    content=json.dumps(chain).encode())


# The misspelling a preparer makes, and keys that only look like table_version.
TYPOS = {
    "camel case": "tableVersion",
    "a space": "table version",
    "capitals": "Table_Version",
    "a shorter name": "version",
    "a hyphen": "table-version",
    "an invisible zero-width space": "table_version\u200b",
}


@pytest.mark.parametrize("case", list(TYPOS))
def test_a_misspelt_pin_is_refused_naming_the_key_and_the_keys_a_hop_carries(env, case):
    key = TYPOS[case]
    _two_versions(env)
    aid = _new_activity(env)
    before = _declared(env)
    for r, outcome in ((_declare(env, aid, [{**GOOD, key: "fy26"}]), "nothing was declared"),
                       (_preview(env, [{**GOOD, key: "fy26"}]), "nothing was resolved")):
        assert r.status_code == 400, (case, r.status_code, r.text[:300])
        bad = _ctx(r).get("bad_hops") or []
        assert [(b.get("index"), b.get("key")) for b in bad] == [
            (0, key if key.isprintable() else ascii(key)[1:-1])], bad
        detail = r.json()["detail"]
        assert outcome in detail, detail
        assert (repr(key) if key.isprintable() else ascii(key)) in detail, detail
        assert all(k in bad[0]["problem"] for k in ACCEPTED), bad[0]
    assert _declared(env) == before                  # no chain stored, no actor stamped


def test_the_control_the_key_spelt_right_is_declared_and_pins_the_version(env):
    """Only the key's spelling differs from the requests above. Spelt right, the hop is
    answered by fy26; misspelt, it was answered by fy27, the newest."""
    _two_versions(env)
    aid = _new_activity(env)
    r = _declare(env, aid, [{**GOOD, "table_version": "fy26"}])
    assert r.status_code == 200, r.text[:300]
    hop, = r.json()["chain"]["hops"]
    assert (hop["requested_table_version"], hop["table_version"], hop["candidates"]) == \
        ("fy26", "fy26", ["U1"])
    run = env.c.post("/calculate/run", headers=env.hdr_a).json()["run"]["id"]
    assert _frozen(env, run, aid)["hops"][0]["table_version"] == "fy26"
    hop, = _preview(env, [{**GOOD, "table_version": "fy26"}]).json()["hops"]
    assert hop["table_version"] == "fy26"


def test_every_unknown_key_of_every_hop_is_named_with_the_other_problems(env):
    """All at once, by index and then key, as every other malformed hop is named."""
    _two_versions(env)
    aid = _new_activity(env)
    chain = [GOOD,
             {**GOOD, "tableVersion": "fy26", "note": "ours", "from_code": 6100},
             {**GOOD, "factorSource": "EPA"}]
    for r in (_declare(env, aid, chain), _preview(env, chain)):
        assert r.status_code == 400, r.text[:300]
        assert [(b["index"], b["key"]) for b in _ctx(r)["bad_hops"]] == [
            (1, "from_code"), (1, "note"), (1, "tableVersion"), (2, "factorSource")]
        assert _ctx(r)["bad_hop_count"] == 4


def test_an_unknown_key_the_response_cannot_carry_is_named_escaped_not_a_500(env):
    """A key holding half of a surrogate pair (JSON's own escape) cannot be encoded as
    UTF-8, and one 5,000 characters long would be quoted whole: each is named escaped
    and cut, in a 400."""
    _two_versions(env)
    aid = _new_activity(env)
    for key, named in (("tbl\ud800", "tbl\\ud800"), ("k" * 5000, "k" * 61 + "...")):
        r = _declare(env, aid, [{**GOOD, key: "fy26"}])
        assert r.status_code == 400, (key[:8], r.status_code, r.text[:200])
        assert [b["key"] for b in _ctx(r)["bad_hops"]] == [named]
        detail = r.json()["detail"]
        assert f"'{named}'" in detail and len(detail) < 1000, detail[:300]
    assert all(chain is None for _, chain, _ in _declared(env))


def test_a_key_spelling_an_escape_is_named_apart_from_the_character_it_spells(env):
    """A zero-width space after table_version, and the six characters '\\u200b' typed out
    after it, are two keys. Each is named so that it reads back as itself: a backslash
    sent is shown escaped too, so the escape a reader sees is never one that was sent."""
    _two_versions(env)
    aid = _new_activity(env)
    named = []
    for key in ("table_version\u200b", "table_version\\u200b"):
        r = _declare(env, aid, [{**GOOD, key: "fy26"}])
        assert r.status_code == 400, r.text[:300]
        named += [b["key"] for b in _ctx(r)["bad_hops"]]
    assert named == ["table_version\\u200b", "table_version\\\\u200b"], named


def test_a_chain_stored_with_an_unknown_key_still_resolves_as_it_did(env):
    """Stored before this, the misspelt pin is read exactly as it was: ignored, the hop
    unpinned and answered by the newest version, under the unchanged stamp. Refusing it
    on read would change what an organisation's next run says about a chain it declared."""
    _two_versions(env)
    aid = _new_activity(env)
    _store(env, aid, [{**GOOD, "tableVersion": "fy26"}])
    run = env.c.post("/calculate/run", headers=env.hdr_a)
    assert run.status_code == 200, run.text[:300]
    frozen = _frozen(env, run.json()["run"]["id"], aid)
    assert (frozen.get("version"), frozen.get("quantifiable")) == (CROSSWALK_VERSION, True)
    assert [(h["table_version"], h["unresolved_reason"]) for h in frozen["hops"]] == [
        ("fy27", None)]


def test_a_key_holding_a_character_that_prints_as_nothing_is_named_escaped(env):
    """str.isprintable() accepts a variation selector, a combining grapheme joiner, a
    Hangul filler and a braille blank, yet each prints as nothing or as a blank, so
    'table_version' followed by one read as table_version itself in the refusal. Each is
    named escaped, so that it reads back as the key sent, at declaration and in the
    preview; nothing is declared."""
    _two_versions(env)
    aid = _new_activity(env)
    for key, named in (("tv\ufe0f", "tv\\ufe0f"), ("table_version\u034f", "table_version\\u034f"),
                       ("table_version\u3164", "table_version\\u3164"),
                       ("table_version\u2800", "table_version\\u2800")):
        for r in (_declare(env, aid, [{**GOOD, key: "fy26"}]),
                  _preview(env, [{**GOOD, key: "fy26"}])):
            assert r.status_code == 400, (named, r.status_code, r.text[:300])
            assert [b["key"] for b in _ctx(r)["bad_hops"]] == [named], _ctx(r)
            assert f"'{named}'" in r.json()["detail"], r.json()["detail"]
            assert named.encode().decode("unicode_escape") == key
    assert all(chain is None for _, chain, _ in _declared(env))
