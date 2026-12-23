"""The rows of an organisation's own chart-of-accounts crosswalks, measured as judgements.

#145 let a tenant register its own CHART_OF_ACCOUNTS -> <scheme> tables. Each row is a
PREPARER JUDGEMENT ("GL 6100 maps to UNSPSC 44121600") and records who added it
(crosswalk_tenant.insert_rows, through attribution.actor_fields). A declared chain's
chart-of-accounts hop resolves through those rows, and the line freezes which TABLE
answered. The reviewer-identity measure counted none of the rows, so a run whose lines
rested on rows added with the shared organisation key reported a complete picture while
leaving a whole class of judgement out. Record `crosswalk_mapping`: ONE ROW IS ONE
JUDGEMENT, its decider classified by `attribution.actor_kind` like every other.

  * LIVE: every row of every table the organisation owns. Platform tables
    (organisation_id NULL) are published reference data, not this tenant's judgement,
    and are never counted.
  * A RUN: the rows that ANSWERED its lines' organisation-owned hops, as they stood at
    calculation. `resolve` freezes them onto the hop (`answering_rows`: id, to_code,
    actor, actor_user_id, at) from the same query that produced the hop's candidates, and
    the run's statement reads them from its own lines — never re-joined to the table, so
    a row added afterwards never enters an already-frozen statement. A row that answers
    many lines is one judgement, counted once per run by its id.
  * BOUNDED: at most MAX_FROZEN_ROWS_PER_HOP rows are frozen per hop. A hop cut there
    says so, and the rows it did not freeze count as no actor recorded, never a person's.
  * A LINE FROZEN BEFORE THIS — an organisation-owned hop that answered but carries no
    `answering_rows` — cannot say who added its rows. They count, by the hop's frozen
    cardinality, as no actor recorded, with the reason: never as zero, never as a
    person's, and never back-filled by reading the table today (the line-level rule
    `attribution._run_declaration_rows` already applies to a declaration's decider).
  * A STATEMENT FROZEN BEFORE THIS carries no `crosswalk_mapping` record at all, so it
    renders as it always did — unless the run's own lines show a hop the organisation's
    table answered. Then it could read CLOSED over rows nobody attributed, so the class
    is reported NOT MEASURED for that run (`not_measured_for_statement`).
  * A platform-owned hop, and an unresolved hop, rest on no row of this tenant's and
    add nothing here. An unresolved chart-of-accounts hop is not "no judgement needed":
    the chain declaring it is still counted (activity_crosswalk_chain), its error is
    reported unquantified, and how many activities carry one is disclosed here.
  * NOR IS IT A CLOSED GAP. No judgement of which code the account maps to was applied to
    such a line (the mapping may never have been made, or sit in a version since retired),
    and an absent row is not an attributed one, yet the pack's reviewer-identity gap read
    CLOSED over it. It now reads OPEN, naming each such hop from the run's own lines and
    the remedy (`unresolved_on_lines`, `gap_clauses`), and so it does over a declared
    chain the engine could not read: whether that rests on such a hop is unknown, and
    unknown is not no. One predicate (`_unresolved_chart_hops`) serves the statement's
    count and the gap, so the two cannot disagree; it reads a line frozen before hops said
    why they failed (crosswalk xw-v1) by its frozen cardinality.
  * A HOP IS NAMED SO THAT IT READS BACK. Its code, and the version it was pinned to when
    no table answered it there, show as sent only when they print as themselves, escaped
    and cut otherwise (crosswalk_chain.named_text): a pasted '6100' and zero-width space is
    not the 6100 a row maps. No row can answer some hops as declared (a code no row may
    carry, a scheme no table maps to, a version no table can be registered at, or one the
    organisation retired: crosswalk_answerable), so the remedy says re-declaring alone
    closes those.
"""
from typing import Optional

from sqlalchemy.orm import Session

from .crosswalk_answerable import TABLE_SCHEMES, counted, no_row_can_answer, pin
from .crosswalk_chain import MAX_NAMED_LENGTH, named_text
from .crosswalk_tenant import (MAX_CODE_LENGTH, MAX_LABEL_LENGTH, OWNER_ORGANISATION,
                               TENANT_FROM_SCHEME)

RECORD = "crosswalk_mapping"
SHORT_LABEL = "rows of the organisation's own chart-of-accounts crosswalks"
LABEL = (f"{SHORT_LABEL} (platform concordances are published reference data, not this "
         f"organisation's judgement, and are never counted)")
TABLE = "crosswalk_mappings"
MAX_FROZEN_ROWS_PER_HOP = 100
MAX_NAMED_UNRESOLVED_HOPS = 10          # the gap names this many; the rest are counted

_NOT_FROZEN_WHY = {
    "before": "{n} row(s) answered {k} hop(s) on lines frozen before a run recorded who "
              "added the rows its hops rested on",
    "cut": "{n} row(s) answered {k} hop(s) beyond the {cap} rows frozen per hop",
}
_NOT_FROZEN_COUNTED = (
    "; they count with no actor recorded: never as a person's, never as zero, and not "
    "read back from the table today, which would describe today rather than the run")
_UNRESOLVED_WHY = (
    "a chart-of-accounts hop that resolved to no row applied no mapping of the "
    "organisation's, so it adds no row here. It is not a hop that needed no judgement: "
    "the chain that declares it is counted under the activities' declared classification "
    "chains, and the hop's error is reported unquantified, not zero")


def answering_rows(rows) -> dict:
    """The rows that answered one hop through the organisation's own table, and who added
    each — frozen onto the hop. Called by `crosswalk.resolve` with the rows it read the
    candidates from, so a candidate and its author cannot come from two moments. Every
    key it returns is in crosswalk.FROZEN_ROW_KEYS, which activity_verdict copies."""
    ordered = sorted(rows, key=lambda r: r.id)
    kept = ordered[:MAX_FROZEN_ROWS_PER_HOP]
    out = {"answering_rows": [{"id": r.id, "to_code": r.to_code, "actor": r.actor,
                               "actor_user_id": r.actor_user_id, "at": r.created_at}
                              for r in kept],
           "answering_rows_cut": len(kept) < len(ordered)}
    if out["answering_rows_cut"]:
        out["answering_rows_note"] = (
            f"{len(kept)} of the {len(ordered)} rows that answered this hop are frozen "
            f"with who added them; the other {len(ordered) - len(kept)} count as no actor "
            f"recorded in the run's reviewer-identity statement, never as a person's")
    return out


def live_rows(db: Session, organisation_id: int) -> list:
    """(actor, at, user_id) for every row of every table this organisation owns, now."""
    from ..models import Crosswalk, CrosswalkMapping
    return db.query(CrosswalkMapping.actor, CrosswalkMapping.created_at,
                    CrosswalkMapping.actor_user_id).join(
        Crosswalk, Crosswalk.id == CrosswalkMapping.crosswalk_id).filter(
        Crosswalk.organisation_id == organisation_id).all()


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _answered_by_own_table(hop) -> bool:
    return (isinstance(hop, dict) and hop.get("table_owner") == OWNER_ORGANISATION
            and _is_count(hop.get("table_id")) and hop.get("unresolved_reason") is None)


def _line_chains(db: Session, run):
    """(activity id, the declared chain's verdict) for every line of the run carrying one."""
    from ..models import EmissionLineItem
    from .frozen import parse_detail
    for aid, details in db.query(EmissionLineItem.activity_id, EmissionLineItem.details)\
            .filter(EmissionLineItem.run_id == run.id):
        xw = parse_detail(details).get("crosswalk")
        if isinstance(xw, dict):
            yield aid, xw


def _line_hops(db: Session, run):
    """(activity id, hop) for every hop frozen on the run's lines."""
    for aid, xw in _line_chains(db, run):
        hops = xw.get("hops")
        for hop in hops if isinstance(hops, list) else ():
            if isinstance(hop, dict):
                yield aid, hop


def _unresolved_chart_hops(xw: dict) -> list:
    """The chart-of-accounts hops of one line's frozen chain that no row answered.

    From crosswalk xw-v2 every hop says why it failed (`unresolved_reason`, None when it
    resolved). A hop frozen before that carries no such key: it failed when its frozen
    cardinality is not a count above zero, and, its own schemes frozen as null, the
    chain's `unresolved_hops` ("FROM->TO", one per failed hop, in order) names them."""
    hops = xw.get("hops") if isinstance(xw.get("hops"), list) else []
    listed = xw.get("unresolved_hops")
    listed = iter(listed if isinstance(listed, list) else ())
    out = []
    for h in (h for h in hops if isinstance(h, dict)):
        if "unresolved_reason" in h:
            if h["unresolved_reason"] is not None and \
                    h.get("from_scheme") == TENANT_FROM_SCHEME:
                out.append(h)
            continue
        n = h.get("cardinality")
        if _is_count(n) and n > 0:
            continue
        frm, _, to = str(next(listed, None) or "").partition("->")
        if (h.get("from_scheme") or frm.strip().upper()) == TENANT_FROM_SCHEME:
            out.append({**h, "from_scheme": TENANT_FROM_SCHEME,
                        "to_scheme": h.get("to_scheme") or to.strip().upper() or None})
    return out


def _answered(hop) -> int:
    """How many rows answered a hop, from its frozen cardinality — at least one, since a
    hop only resolves through a row."""
    n = hop.get("cardinality")
    return n if _is_count(n) and n > 0 else 1


def run_rows(db: Session, run) -> tuple:
    """(rows, detail) for the rows this run's lines rest on, read from what the lines
    FROZE. `rows` is one (actor, at, user_id) per row; `detail` is merged into the run
    statement's `crosswalk_mapping` record.

    Keyed by (table id, from code): every line resting on that pair was answered by the
    same rows. A row frozen on any of them counts once by id; rows a key answered beyond
    those frozen (the hop predates the freeze, or was cut at the cap) count with no actor.
    """
    frozen, answered, listed = {}, {}, set()
    unresolved = {aid for aid, xw in _line_chains(db, run) if _unresolved_chart_hops(xw)}
    for _aid, hop in _line_hops(db, run):
        if not _answered_by_own_table(hop):
            continue
        key = (hop["table_id"], hop.get("from_code"))
        answered[key] = max(answered.get(key, 0), _answered(hop))
        known = frozen.setdefault(key, {})
        rows = hop.get("answering_rows")
        if isinstance(rows, list):
            listed.add(key)
        for r in rows if isinstance(rows, list) else ():
            if isinstance(r, dict) and _is_count(r.get("id")):
                known[r["id"]] = (r.get("actor"), r.get("at"), r.get("actor_user_id"))
    out, short = [], {"before": [0, 0], "cut": [0, 0]}      # why: [rows, hops]
    for key, n in answered.items():
        out.extend(frozen[key].values())
        gap = max(0, n - len(frozen[key]))
        out.extend([(None, None, None)] * gap)
        if gap:
            why = short["cut" if key in listed else "before"]
            why[0], why[1] = why[0] + gap, why[1] + 1
    missing = short["before"][0] + short["cut"][0]
    detail = {"hops_answered_by_own_table": len(answered),
              "rows_without_a_frozen_author": missing,
              "rows_beyond_the_frozen_cap": short["cut"][0],
              "activities_with_an_unresolved_chart_of_accounts_hop": len(unresolved)}
    if missing:
        detail["rows_without_a_frozen_author_why"] = "; ".join(
            _NOT_FROZEN_WHY[w].format(n=n, k=k, cap=MAX_FROZEN_ROWS_PER_HOP)
            for w, (n, k) in short.items() if n) + _NOT_FROZEN_COUNTED
    if unresolved:
        detail["unresolved_chart_of_accounts_hops_why"] = _UNRESOLVED_WHY
    return out, detail


def not_measured_for_statement(db: Session, run, statement) -> Optional[dict]:
    """For a statement frozen BEFORE this record class existed: the hops on the run's own
    lines that the organisation's table answered, which that statement could not count.
    None when the statement already measures the class, is unreadable (the pack already
    reports it NOT MEASURED), or the run rests on no such hop — then it renders as it was
    frozen, and its content_hash holds."""
    if not isinstance(statement, dict) or any(
            isinstance(r, dict) and r.get("record") == RECORD
            for r in statement.get("by_record") or []):
        return None
    answered = {}
    for _aid, hop in _line_hops(db, run):
        if _answered_by_own_table(hop):
            key = (hop["table_id"], hop.get("from_code"))
            answered[key] = max(answered.get(key, 0), _answered(hop))
    if not answered:
        return None
    rows = sum(answered.values())
    return {"record": RECORD, "label": LABEL, "hops": len(answered), "rows": rows,
            "why": (f"{rows} row(s) of the organisation's own chart-of-accounts "
                    f"crosswalks answered {len(answered)} hop(s) on this run's lines, and "
                    f"its statement ({statement.get('version')}) was frozen before such "
                    f"rows were counted as judgements. Its lines do not record who added "
                    f"them, and reading the table today would describe today, not the "
                    f"run, so they are NOT MEASURED for this run: counted neither as a "
                    f"person's nor as nobody's.")}


# `pinned_version` is the version a hop no table answered was pinned to, read from its
# line's reason (crosswalk_answerable.pin); None when the line names none.
_HOP_NAME_KEYS = ("from_code", "to_scheme", "table_owner", "table_id", "table_version",
                  "retired_at", "pinned_version")


def _hop_key(h: dict) -> tuple:
    """A hop as the gap tells hops apart: its names, then whether no row can answer it as
    declared (crosswalk_answerable), judged on the hop as frozen, its texts uncut."""
    return tuple({**h, "pinned_version": pin(h)[0]}.get(k) for k in _HOP_NAME_KEYS) + (
        no_row_can_answer(h),)


def _as_listed(key: tuple, activities: int) -> dict:
    """One hop as the gap lists it: each text as frozen, cut to MAX_NAMED_LENGTH
    characters, with `cut` giving the full length of each text it cut."""
    hop = dict(zip(_HOP_NAME_KEYS, key))
    cut = {k: len(v) for k, v in hop.items() if isinstance(v, str) and len(v) > MAX_NAMED_LENGTH}
    answer = {"no_row_can_answer_as_declared": key[-1]}
    hop.update({k: hop[k][:MAX_NAMED_LENGTH] for k in cut})
    return {**hop, "activities": activities, **answer, **({"cut": cut} if cut else {})}


def unresolved_on_lines(db: Session, run) -> Optional[dict]:
    """The chart-of-accounts hops on the run's own lines that no row answered, each with
    how many activities rest on it, and how many lines' declared chains could not be read
    at all — read from what the lines FROZE, never from the tables. None when there are
    neither, so a run resting on no such hop renders its gap as it always did."""
    hops, activities, unreadable = {}, set(), set()
    for aid, xw in _line_chains(db, run):
        if not isinstance(xw.get("hops"), list):
            if xw.get("declared"):
                unreadable.add(aid)
            continue
        for h in _unresolved_chart_hops(xw):
            hops.setdefault(_hop_key(h), set()).add(aid)
            activities.add(aid)
    if not activities and not unreadable:
        return None
    named = sorted(hops.items(), key=lambda kv: (-len(kv[1]), [str(v) for v in kv[0]]))
    return {"activities": len(activities), "hop_count": len(hops),
            "hops": [_as_listed(key, len(aids))
                     for key, aids in named[:MAX_NAMED_UNRESOLVED_HOPS]],
            **counted([key[-1] for key in hops]),
            "activities_whose_chain_could_not_be_read": len(unreadable)}


def on_lines(db: Session, run, statement) -> tuple:
    """What the run's own frozen lines add to its reviewer-identity gap, in the order
    evidence_pack._identity_gap takes them: (not_measured_for_statement,
    unresolved_on_lines). Read from the lines, never from the tables."""
    return not_measured_for_statement(db, run, statement), unresolved_on_lines(db, run)


# --- how the pack's reviewer-identity gap words the class ---------------------------------

def record_of(attribution: dict) -> Optional[dict]:
    for r in attribution.get("by_record") or []:
        if isinstance(r, dict) and r.get("record") == RECORD:
            return r
    return None


def without_frozen_author(attribution: dict) -> int:
    rec = record_of(attribution) or {}
    n = rec.get("rows_without_a_frozen_author")
    return n if _is_count(n) and n > 0 else 0


def _activities(n: int) -> str:
    return f"{n} activit{'y' if n == 1 else 'ies'}"


def _shown(h: dict, key: str):
    """One text of a listed hop as the prose names it (named_text), ending '...' when the
    list cut it, as named_text ends a name it cuts; anything else as it is."""
    v = h.get(key)
    if not isinstance(v, str):
        return v
    shown = named_text(v)
    return shown[:MAX_NAMED_LENGTH - 3] + "..." if key in (h.get("cut") or {}) else shown


def _hop_named(h: dict) -> str:
    """A hop as the gap names it: by scheme, code and table, never by the engine's prose
    (which can carry a retirement reason), each text as `_shown`, so a code holding a
    character that does not print as itself never reads as the code a row maps. A pin to
    a version the organisation retired is named so: its mapping may well have been made."""
    t = {k: _shown(h, k) for k in _HOP_NAME_KEYS}
    code, pinned = f" {t['from_code']}" if t["from_code"] else "", t["pinned_version"]
    retired = f"which the organisation retired at {t['retired_at']}"
    if t["table_owner"] == OWNER_ORGANISATION:
        where = "the organisation's own table" + (
            f" {t['table_id']}, version {t['table_version']}" if _is_count(t["table_id"])
            else f", pinned to version {pinned}, {retired}" if t["retired_at"] and pinned
            else f", pinned to a version {retired}" if t["retired_at"]
            else f", which has no live version {pinned}" if pinned
            else ", no version of which answered it")
    elif t["table_owner"]:
        where = f"{t['table_owner']} table {t['table_id']}, version {t['table_version']}"
    else:
        where = (f"version {t['table_version']}" if t["table_version"]
                 else f"no table at version {pinned}" if pinned else "no table")
    marked = "; no row can answer it as declared" if h.get("no_row_can_answer_as_declared") \
        else ""
    return (f"{TENANT_FROM_SCHEME}{code} -> {t['to_scheme']} "
            f"({where}; {_activities(h.get('activities') or 0)}{marked})")


def _unresolved_found(rec: Optional[dict], lines: Optional[dict]) -> Optional[dict]:
    """What the gap says about hops no row answered: from the run's lines, which name
    them, and never fewer activities than the statement froze; from the statement alone
    when no lines are read (the hops then go unnamed, and unreadable chains unknown)."""
    counted = (rec or {}).get("activities_with_an_unresolved_chart_of_accounts_hop")
    counted = counted if _is_count(counted) else 0
    if lines is None:
        return {"activities": counted, "hop_count": None, "hops": None,
                "hops_no_row_can_answer_as_declared": None,
                "activities_whose_chain_could_not_be_read": None} if counted else None
    found = {**lines, "activities": max(counted, lines.get("activities") or 0)}
    return found if found["activities"] or found.get(
        "activities_whose_chain_could_not_be_read") else None


def _unresolved_clauses(found: dict, per_hop: str) -> tuple:
    """(why, remedies) for hops no row answered and chains that could not be read."""
    why, remedy, n = "", [], found["activities"]
    if n:
        why += (f" {_activities(n)} in this run rest{'s' if n == 1 else ''} on a "
                f"chart-of-accounts hop that resolved to no row, so no judgement of which "
                f"code the account maps to was applied to {'it' if n == 1 else 'them'}, "
                f"and an absent row is not an attributed one")
        hops = found.get("hops")
        if hops:
            more = (found.get("hop_count") or len(hops)) - len(hops)
            why += (": " + "; ".join(_hop_named(h) for h in hops)
                    + (f"; and {more} more hop{'s' if more != 1 else ''}" if more > 0 else ""))
        why += ". Each line's frozen chain lists them under crosswalk.unresolved_hops."
        unknown = found.get("hops_no_row_can_answer_as_declared_unknown_reason")
        why += f" {unknown}." if unknown else ""
        remedy.append(
            "For each chart-of-accounts hop that resolved to no row, have a person, under "
            "their own credential, add the row it needs to the version of the "
            "organisation's own table it resolves against; where that version is retired or "
            "missing, or there is no table, register one holding every row the chains need "
            "(rows are add-only, and a retired version takes none), and re-declare any chain "
            "pinned to another version against it, or unpin it; or re-declare the chain "
            "naming a code and version that table maps. Then recompute: the next run freezes "
            f"who added each row its hops rest on, {per_hop}.")
        k = found.get("hops_no_row_can_answer_as_declared")
        k = found.get("hops_known_no_row_can_answer_as_declared") if k is None else k
        if k:
            remedy.append(
                f"No row can answer {k} of these hops as declared (each one named says so): "
                f"a row's code is at most {MAX_CODE_LENGTH} characters, each printing as "
                f"itself (a code is named with an escape, such as \\u200b, for one that does "
                f"not), a table's version is at most {MAX_LABEL_LENGTH} characters, each "
                f"printing as itself, a version the organisation retired takes no rows and is "
                f"not registered again, and a table maps the chart of accounts only to "
                f"{', '.join(TABLE_SCHEMES)}. Have a person re-declare each such chain under "
                f"their own credential, naming a code and scheme that table maps and a "
                f"version it has, or no version, and recompute.")
    m = found.get("activities_whose_chain_could_not_be_read")
    if m:
        why += (f" {_activities(m)} in this run declare{'s' if m == 1 else ''} a "
                f"classification chain that could not be read, so whether it rests on a "
                f"chart-of-accounts hop no row answered cannot be determined, and is not "
                f"taken as no. Each line says why under crosswalk.reason.")
        remedy.append("Have a person re-declare each chain that could not be read, under "
                      "their own credential, and recompute.")
    return why, remedy


def gap_clauses(attribution: dict, not_measured: Optional[dict],
                unresolved: Optional[dict] = None) -> dict:
    """The sentences and remedies the crosswalk class adds to the reviewer-identity gap.
    Empty strings and an empty list when the statement neither counts the class nor
    misses it, and no line rests on a chart-of-accounts hop no row answered, so every
    other statement renders exactly as before. `unresolved` is `unresolved_on_lines`;
    when there are such hops, `unresolved` in the result says so, and the gap is OPEN."""
    rec = record_of(attribution)
    out = {"basis": "", "why": "", "remedy": []}
    # A run freezes who added at most the cap of rows per hop, so no remedy promises more.
    per_hop = f"up to {MAX_FROZEN_ROWS_PER_HOP} per hop"
    recompute = (f"Recompute the run: it freezes who added each crosswalk row its lines "
                 f"rest on, {per_hop}.")
    if rec is not None:
        out["basis"] = (", and the rows of its own chart-of-accounts crosswalks from the "
                        "hops of its own lines")
        nobody = (rec.get("judgements") or 0) - (rec.get("by_a_named_person") or 0)
        parts = [f"{rec.get(k)} {phrase}" for k, phrase in (
            ("no_actor_recorded", "with no actor recorded"),
            ("by_an_impersonal_credential", "by a credential naming no person"),
            ("by_the_engine", "by the engine")) if rec.get(k)]
        if parts:
            out["why"] += (f" By table row, the {SHORT_LABEL} — {nobody} of "
                           f"{rec.get('judgements')} name no person ({', '.join(parts)}).")
        missing = without_frozen_author(attribution)
        cut = rec.get("rows_beyond_the_frozen_cap")
        cut = cut if _is_count(cut) and cut > 0 else 0
        if missing:
            out["why"] += (" " + str(rec.get("rows_without_a_frozen_author_why")
                                     or f"{missing} row(s) carry no frozen author.")
                           .rstrip(".") + ".")
        if missing > cut:
            out["remedy"].append(recompute)
        if cut:
            out["remedy"].append(
                f"Nothing short of a new version of the table mapping every account code "
                f"the chains need to at most {MAX_FROZEN_ROWS_PER_HOP} codes, each row "
                f"added under a person's own credential, with any chain pinned to the "
                f"old version re-declared against the new version, or unpinned, and a "
                f"recompute: a run freezes who added that many rows per hop, and "
                f"recomputing alone freezes no more.")
        if (rec.get("by_an_impersonal_credential") or rec.get("by_the_engine")
                or (rec.get("no_actor_recorded") or 0) > missing):
            # Every step, since leaving any one out was a way to follow this and not close
            # the gap: a chain pinned to the old version keeps resting on its rows, and an
            # unpinned hop takes the newest version, so a row left out of that leaves its
            # chain unresolved.
            out["remedy"].append(
                "Register a new version of the table and add to it, under a person's own "
                "credential, every row the chains need, not only those naming no person: "
                "rows are add-only, so the old ones cannot be re-attributed, and an "
                "unpinned hop resolves through the newest version alone. Have a person "
                "re-declare any chain pinned to the old version against the new one, or "
                f"unpin it. Then recompute: the next run freezes who added each row it "
                f"rests on, {per_hop}.")
    if not_measured:
        out["why"] += " " + not_measured["why"]
        out["remedy"].append(recompute)
    found = _unresolved_found(rec, unresolved)
    if found:
        why, remedy = _unresolved_clauses(found, per_hop)
        out["why"] += why
        out["remedy"].extend(remedy)
        out["unresolved"] = found
    return out
