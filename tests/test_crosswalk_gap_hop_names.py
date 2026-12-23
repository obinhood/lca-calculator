"""The reviewer-identity gap names a hop's code as it was sent only when it prints as itself.

Reproduced on db00ad7: a table mapped GL 6100, and a person declared a chain through
"6100" followed by a pasted zero-width space. Declaration accepted it, the hop was
unresolved, and the gap named it "CHART_OF_ACCOUNTS 6100 -> UNSPSC (...)", exactly as the
mapped 6100 reads. Its first remedy could not be followed: a row with that code is refused
(400), and adding 6100 again changes nothing. Codes holding a bidirectional override, a line
break, or 5,000 characters were echoed whole into the prose, which is inside content_hash,
and so was a to_scheme no table may map to, whose remedy (register a table) is refused too.

Now every text the gap names is shown escaped when it does not print as itself, and cut,
as an unknown hop key is (crosswalk_chain.named_text); the structured list keeps the text as
frozen, cut; and the remedy says which hops no row can answer as declared, and that only
re-declaring their chains closes them, which each test below then performs over HTTP.

Each test fails by assertion on the tree before the change.
"""
import pytest

from tests.test_crosswalk_row_attribution import COA, UNSPSC, _add, _table
from tests.test_judgement_attribution import (  # noqa: F401  (client, env: fixtures)
    _gap, _own, _pack, _run, client, env,
)

NO_ROW = "No row can answer"           # the remedy's sentence for such hops
MARKED = "; no row can answer it as declared)"      # how such a hop's name ends


def _declare(e, aid, code, to=UNSPSC):
    r = e.c.post("/activities/crosswalk_chain", headers=e.person,
                 params={"activity_ids": str(aid)},
                 json=[{"from_scheme": COA, "from_code": code, "to_scheme": to}])
    assert r.status_code == 200, r.text


def _decoded(named: str) -> str:
    """A name read back: each escape it shows, decoded."""
    return named.encode("latin-1", "backslashreplace").decode("unicode_escape")


def _named(gap, code: str) -> str:
    """The code as the gap's prose names it, read from the text between the scheme and
    the arrow."""
    why = gap["why_absent"]
    start = why.index(f"{COA} ") + len(COA) + 1
    return why[start:why.index(" -> ", start)]


# The code declared, what the gap must name it as, and whether a row could carry it. The
# rest print as themselves to str.isprintable(), so a row can carry them: a backslash,
# which a name shows escaped so that an escape it shows is never one that was sent, and
# characters that print as nothing or as a blank, which a name shows escaped too.
CODES = {
    "a pasted zero-width space": ("6100\u200b", "6100\\u200b", False),
    "a bidirectional override": ("6999\u202eDESOLC", "6999\\u202eDESOLC", False),
    "a line break": ("69\n99", "69\\n99", False),
    "a code spelling an escape": ("61\\00", "61\\\\00", True),
    "a variation selector": ("6100\ufe0f", "6100\\ufe0f", True),
    "a combining grapheme joiner": ("6100\u034f", "6100\\u034f", True),
    "a Hangul filler": ("6100\u3164", "6100\\u3164", True),
    "a braille blank": ("6100\u2800", "6100\\u2800", True),
}


@pytest.mark.parametrize("case", list(CODES))
def test_a_code_is_named_so_that_it_reads_back_as_the_code_frozen(env, case):
    code, named, a_row_can = CODES[case]
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, env.act, code)
    gap = _gap(_pack(env, _run(env)))
    why = gap["why_absent"]
    assert why.startswith("OPEN"), why
    assert _named(gap, code) == named, why
    assert _decoded(_named(gap, code)) == code
    assert all(ch.isprintable() for ch in why), [c for c in why if not c.isprintable()]
    hop, = gap["unresolved_chart_of_accounts_hops"]["hops"]
    assert (hop["from_code"], hop.get("cut")) == (code, None), hop      # as frozen
    assert hop.get("no_row_can_answer_as_declared") is (not a_row_can), hop
    assert (MARKED in why) is (not a_row_can), why
    assert (NO_ROW in gap["what_would_close_it"]) is (not a_row_can)


@pytest.mark.parametrize("code", ["61\\00", "6100\ufe0f"], ids=["backslash", "selector"])
def test_a_code_shown_escaped_that_a_row_can_carry_is_closed_by_adding_the_row(env, code):
    """Shown escaped, but every character is one a row's code may hold, so the first step
    of the remedy is one the API accepts: the row is added, and the next run closes."""
    xw = _table(env, "fy25")
    _add(env, env.person, xw, ("6100", "U1"))
    _declare(env, env.act, code)
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("OPEN")
    _add(env, env.person, xw, (code, "U2"))
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]


def test_the_control_a_code_that_prints_as_itself_is_named_as_sent(env):
    """Only the code differs from the cases above: it prints as itself, so it is named as
    sent, and a row can carry it, so the remedy adds no sentence about hops no row can
    answer."""
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, env.act, "6999")
    gap = _gap(_pack(env, _run(env)))
    assert _named(gap, "6999") == "6999", gap["why_absent"]
    assert MARKED not in gap["why_absent"], gap["why_absent"]
    assert NO_ROW not in gap["what_would_close_it"], gap["what_would_close_it"]
    assert gap["unresolved_chart_of_accounts_hops"].get(
        "hops_no_row_can_answer_as_declared") == 0


# The code, its name, and the hop as listed (code, cut). A code longer than a row takes is
# cut in both; one short enough whose name, escaped, is not is cut in the name alone.
LONG = {
    "longer than a row takes": ("7" * 5000, "7" * 61 + "...", ("7" * 64, {"from_code": 5000})),
    "named longer than it is": ("6100" + "\u200b" * 20, ("6100" + "\\u200b" * 20)[:61] + "...",
                                ("6100" + "\u200b" * 20, None)),
}


@pytest.mark.parametrize("case", list(LONG))
def test_a_code_whose_name_runs_past_64_characters_is_named_cut(env, case):
    code, named, listed = LONG[case]
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, env.act, code)
    gap = _gap(_pack(env, _run(env)))
    assert _named(gap, code) == named, gap["why_absent"][:300]
    assert len(gap["why_absent"]) < 4000, len(gap["why_absent"])
    hop, = gap["unresolved_chart_of_accounts_hops"]["hops"]
    assert (hop["from_code"], hop.get("cut")) == listed, hop
    # Judged on the code uncut: 64 sevens would fit a row, 5,000 do not.
    assert hop.get("no_row_can_answer_as_declared") is True and MARKED in gap["why_absent"]


@pytest.mark.parametrize("case", ["code", "scheme"])
def test_a_hop_no_row_can_answer_is_closed_by_re_declaring_its_chain_alone(env, case):
    """The remedy names the hops no row can answer as declared. Its other steps are
    refused for them, as the API is asked here; re-declaring the chain closes the gap."""
    xw = _table(env, "fy25")
    _add(env, env.person, xw, ("6100", "U1"))
    code, to = ("6100\u200b", UNSPSC) if case == "code" else ("6100", "UNSPSCX")
    _declare(env, env.act, code, to)
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    remedy = gap["what_would_close_it"]
    assert f"{NO_ROW} 1 of these hops as declared" in remedy, remedy
    assert MARKED in gap["why_absent"], gap["why_absent"]
    assert "re-declare each such chain" in remedy, remedy
    assert gap["unresolved_chart_of_accounts_hops"].get(
        "hops_no_row_can_answer_as_declared") == 1
    if case == "code":                  # the row it would need is refused
        r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.person,
                       json=[{"from_code": code, "to_code": "U1"}])
    else:                               # and so is a table to that scheme
        r = env.c.post("/crosswalks/own", headers=env.admin, json={"source": "our ledger"},
                       params={"from_scheme": COA, "to_scheme": to, "table_version": "fy26"})
    assert r.status_code == 400, r.text
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("OPEN")
    _declare(env, env.act, "6100")
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]


def test_hops_named_past_the_cap_are_still_counted_when_no_row_can_answer_them(
        env, monkeypatch):
    """Two such hops and an ordinary one, with one hop named: the count covers them all."""
    from app.services import attribution_crosswalk
    monkeypatch.setattr(attribution_crosswalk, "MAX_NAMED_UNRESOLVED_HOPS", 1)
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, env.act, "6999")
    _declare(env, _own(env, source_file="second.csv"), "6998\u200b")
    _declare(env, _own(env, source_file="third.csv"), "6100", "UNSPSCX")
    gap = _gap(_pack(env, _run(env)))
    listed = gap["unresolved_chart_of_accounts_hops"]
    assert (listed["hop_count"], len(listed["hops"]),
            listed.get("hops_no_row_can_answer_as_declared")) == (3, 1, 2), listed
    assert f"{NO_ROW} 2 of these hops as declared" in gap["what_would_close_it"]


# The code declared, the row that answers it, and whether a row's code may be that.
SHARP = {
    "33 sharp s, frozen as 66 S": ("\u00df" * 33, "\u00df" * 33, True),
    "65 S, which 32 sharp s and an S upper-case to": ("S" * 65, "\u00df" * 32 + "S", True),
    "the control, 65 sevens": ("7" * 65, "7" * 65, False),
}


@pytest.mark.parametrize("case", list(SHARP))
def test_a_code_is_judged_as_a_row_takes_it_not_as_the_line_froze_it(env, case):
    """A code is frozen upper-cased, so 33 sharp s are frozen as 'SS' * 33, 66 characters,
    yet a row whose code is the 33 sharp s is within 64 characters and is stored as those
    66, so it answers the hop: not marked, and adding that row closes the gap. So is any
    code some shorter text upper-cases to. The control, 65 sevens, which only itself
    upper-cases to, is refused as a row: marked, and the gap stays open."""
    code, row, a_row_can = SHARP[case]
    xw = _table(env, "fy25")
    _add(env, env.person, xw, ("6100", "U1"))
    _declare(env, env.act, code)
    gap = _gap(_pack(env, _run(env)))
    hop, = gap["unresolved_chart_of_accounts_hops"]["hops"]
    assert (hop["from_code"], hop.get("cut")) == (code.upper()[:64], {"from_code": len(
        code.upper())}), hop
    assert hop.get("no_row_can_answer_as_declared") is (not a_row_can), hop
    assert (MARKED in gap["why_absent"]) is (not a_row_can), gap["why_absent"]
    assert row.upper() == code.upper()
    r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.person,
                   json=[{"from_code": row, "to_code": "U2"}])
    assert r.status_code == (200 if a_row_can else 400), r.text
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("CLOSED" if a_row_can else "OPEN"), gap["why_absent"]
