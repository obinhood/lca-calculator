"""A tenant's OWN crosswalk: its chart of accounts mapped to UNSPSC, CPC, NAICS and the rest.

Concordances between published schemes are platform reference data (services/crosswalk.py,
admin-gated). The first hop of a spend line's chain is a different object. GL 6100
"Office supplies" -> UNSPSC 44121600 is the PREPARER's judgement about its own ledger, and
no publisher can supply it. Until this module a tenant had nowhere to record it, so a
declared chain starting at CHART_OF_ACCOUNTS had no table to resolve against and its line
was reported as carrying unquantified crosswalk error.

THE RULES, each enforced here or by the schema:

  * FROM CHART_OF_ACCOUNTS ONLY, to any other scheme. Every other pair stays platform
    reference data: a tenant registering CPA -> CPC would be publishing a concordance
    (and the CHECK `ck_crosswalk_tenant_from_coa` refuses such a row outright).
  * VISIBLE TO ITS ORGANISATION ONLY. Every read and write here filters on the caller's
    organisation, and another tenant's table id is 404, never 403, so a table's existence
    is not disclosed.
  * OWN SHADOWS PLATFORM, ENTIRELY (`select_table`). When an organisation has any table for
    a pair, a hop for that pair resolves against its own tables only. A pinned version it
    does not have is UNRESOLVED, never answered by a platform table: the preparer named
    the table, and a different one silently answering is the failure version pinning
    exists to stop. With none of its own, the platform tables answer, as before. Every
    other hop, and every caller that passes no organisation, reads platform tables only,
    so no input reaches another organisation's table.
  * ATTRIBUTED, ADD-ONLY. The table records who registered it, each row who added it and
    when (`attribution.actor_fields`). There is no edit or delete: a frozen run may rest
    on a row, so a changed mapping is a new table version.
  * A BATCH IS ALL OR NOTHING (`validate_rows`). One malformed row refuses the batch with
    every bad row named, and nothing is added. A row already in the table is reported as
    already present and left unchanged. The platform's own row endpoint applies the same
    rules.
  * RETIRED, NEVER DELETED (`retire_own`). An unpinned hop resolves against the
    organisation's newest table, so a version registered by mistake would otherwise answer
    every unpinned chain for good. A retired table answers no new lookup: an unpinned hop
    takes the newest LIVE version; a hop pinned to the retired version is unresolved,
    naming when and why, and by whom in keys of its own (`select_table`); an organisation
    whose every version for the pair is retired gets unresolved, never a platform table.
    The table keeps its id and rows because frozen lines name it, takes no more rows, and
    is not reinstated: a mistaken retirement is undone by registering a new version.
"""
import unicodedata
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Crosswalk, CrosswalkMapping
from .crosswalk import FROZEN_RETIREMENT_KEYS, SCHEMES, _norm, hop_family_verdict
from .lifecycle import paginate, safe_row

TENANT_FROM_SCHEME = "CHART_OF_ACCOUNTS"
OWNER_PLATFORM = "platform"
OWNER_ORGANISATION = "organisation"

MAX_ROWS_PER_BATCH = 5000
MAX_CODE_LENGTH = 64
MAX_NOTE_LENGTH = 2000
MAX_LABEL_LENGTH = 200       # source, licence, table_version
MAX_URL_LENGTH = 2000
ROW_KEYS = frozenset(("from_code", "to_code", "partial", "note"))


class CrosswalkRefused(Exception):
    """A refusal with its HTTP status and the context a caller acts on."""

    def __init__(self, status: int, message: str, **context):
        super().__init__(message)
        self.status, self.message, self.context = status, message, context


# --- which table a hop resolves against -------------------------------------------------

def select_table(db: Session, from_scheme: str, to_scheme: str,
                 table_version: Optional[str], org_id: Optional[int],
                 retired: Optional[dict] = None):
    """(table or None, owner or None, reason when None). Schemes arrive normalised.

    The ONE place resolution decides whose table answers. Platform reads always carry
    `organisation_id IS NULL`, so a caller with no organisation, or a hop not from the
    chart of accounts, can never reach a tenant's table.

    A hop pinned to a version the organisation retired is unresolved, and its reason says
    when and why but never WHO: prose is frozen onto lines that the external assuror reads,
    and the reducer that shows it a role reads keys, not sentences. Who goes into `retired`
    when the caller passes a dict: crosswalk.FROZEN_RETIREMENT_KEYS, from the same row.
    """
    if from_scheme == TENANT_FROM_SCHEME and org_id is not None:
        own = db.query(Crosswalk).filter(Crosswalk.organisation_id == org_id,
                                         Crosswalk.from_scheme == from_scheme,
                                         Crosswalk.to_scheme == to_scheme)
        if own.first() is not None:
            if table_version:
                xw = own.filter(Crosswalk.table_version == table_version).first()
                if xw is None:
                    return None, OWNER_ORGANISATION, (
                        f"this organisation's own {from_scheme} -> {to_scheme} table has "
                        f"no version {table_version!r}. A platform table is never "
                        f"substituted for an organisation's own: register that version, "
                        f"or pin one it has")
                if xw.retired_at is not None:
                    if retired is not None:
                        retired.update({k: getattr(xw, k) for k in FROZEN_RETIREMENT_KEYS})
                    return None, OWNER_ORGANISATION, (
                        f"version {table_version!r} of this organisation's own "
                        f"{from_scheme} -> {to_scheme} table was retired at "
                        f"{xw.retired_at}: "
                        f"{xw.retirement_reason}. A retired table answers no new lookup "
                        f"and no other table is substituted: pin a live version")
                return xw, OWNER_ORGANISATION, None
            xw = own.filter(Crosswalk.retired_at.is_(None)) \
                .order_by(Crosswalk.id.desc()).first()
            if xw is None:
                return None, OWNER_ORGANISATION, (
                    f"every version of this organisation's own {from_scheme} -> "
                    f"{to_scheme} table is retired. A platform table is never "
                    f"substituted for an organisation's own: register a new version")
            return xw, OWNER_ORGANISATION, None
    xw = platform_table(db, from_scheme, to_scheme, table_version)
    if xw is None:
        return None, None, (f"no registered {from_scheme} -> {to_scheme} crosswalk"
                            f"{f' at version {table_version}' if table_version else ''}")
    return xw, OWNER_PLATFORM, None


def platform_table(db: Session, from_scheme: str, to_scheme: str,
                   table_version: Optional[str]) -> Optional[Crosswalk]:
    """The newest PLATFORM table for the pair, at `table_version` (stripped) if given.

    A stored version is read as a pin is (crosswalk_chain.pinned_version). Platform
    registration stored the version as sent until it stripped it, so a table stored as
    ' 2.1 ' could otherwise be pinned by no hop, and registering '2.1' again would add a
    second, empty table that every unpinned hop then resolved against."""
    from .crosswalk_chain import pinned_version
    q = db.query(Crosswalk).filter(Crosswalk.organisation_id.is_(None),
                                   Crosswalk.from_scheme == from_scheme,
                                   Crosswalk.to_scheme == to_scheme) \
        .order_by(Crosswalk.id.desc())
    if not table_version:
        return q.first()
    return next((t for t in q if pinned_version(t.table_version) == table_version), None)


# --- rows: validated as a batch, added once ---------------------------------------------

# What text a person writes never holds: control characters (NUL among them), surrogates,
# line and paragraph separators, and the bidirectional embedding, override and isolate
# controls, each of which reorders the text shown after it, so a sentence holding one can
# read differently from what it says. The marks a script needs (LRM, RLM, ALM) do not.
_NOT_TEXT = frozenset(("Cc", "Cs", "Zl", "Zp"))
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_KINDS = {"code": "which does not print as itself (a control or format character, or a "
                  "space other than U+0020)",
          "label": "which is not text on one line (a control character, a line break, or "
                   "a bidirectional control that reorders the text around it)",
          "prose": "which is not text (a control character, a line or paragraph separator "
                   "other than LF and CR, or a bidirectional control that reorders the "
                   "text around it)"}


def _unprintable(value: str, kind: str = "code") -> Optional[str]:
    """The first character of `value` its kind of text refuses ('U+200B'), or None.

    ONE rule set for every text a crosswalk stores, by what the text is for. A CODE
    (from_code, to_code, table_version, url) names something, so it must be wholly
    `str.isprintable()`: no control or format character, and no space but U+0020. Each
    such character prints as nothing or as a plain space, so 'fy27' and 'fy27' followed
    by a zero-width space were listed as the same version while hops resolved against
    both. A LABEL (source, licence) and PROSE (a row's note, a retirement reason) are
    read, never matched, and may be in any script: they refuse only what is not text
    (`_NOT_TEXT`, `_BIDI_CONTROLS`). The joiners, directional marks, soft hyphens and
    zero-width spaces that Persian, Hindi, Hebrew, Arabic, Khmer and emoji are written
    with are text. Prose may also break lines with LF or CR and indent with a tab.
    """
    for ch in value:
        if ch.isprintable() or (kind != "code" and ch not in _BIDI_CONTROLS and (
                unicodedata.category(ch) not in _NOT_TEXT
                or (kind == "prose" and ch in "\t\n\r"))):
            continue
        return f"U+{ord(ch):04X}"
    return None


def _unprintable_problem(name: str, value: str, kind: str = "code") -> Optional[str]:
    bad = _unprintable(value, kind)
    return None if bad is None else (
        f"{name} contains the character {bad}, {_KINDS[kind]}: remove it")


def _code_problem(key: str, value) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return f"{key} must be a non-empty string"
    if len(value.strip()) > MAX_CODE_LENGTH:
        return f"{key} is longer than {MAX_CODE_LENGTH} characters"
    return _unprintable_problem(key, value.strip())


def _note(note) -> tuple:
    """(the note as stored, its problem). A blank note is no note: stored as NULL, it is
    not counted as a text qualifier."""
    if note is None:
        return None, None
    if not isinstance(note, str) or len(note.strip()) > MAX_NOTE_LENGTH:
        return None, f"note must be a string of at most {MAX_NOTE_LENGTH} characters"
    return note.strip() or None, _unprintable_problem("note", note.strip(), "prose")


def _contradictory_repeats(valid: list) -> list:
    """A bad-row entry for every index of a pair the batch gives twice with different
    `partial` or `note`. Rows are keyed by (from_code, to_code) and only one is kept, so
    which qualifier survived was decided by row order: a clean row ahead of a partial one
    stored the pair as a clean correspondence. Identical repeats are not refused."""
    groups = {}
    for i, r in valid:
        groups.setdefault((r["from_code"], r["to_code"]), []).append((i, r))
    bad = []
    for (f, t), group in groups.items():
        if len({(r["partial"], r["note"]) for _, r in group}) > 1:
            idx = [i for i, _ in group]
            at = ", ".join(map(str, idx[:10])) + (", ..." if len(idx) > 10 else "")
            bad += [{"index": i, "problems": [
                f"the pair {f} -> {t} is given at indexes {at} with different partial or "
                f"note values; one pair is one row, so state its qualifier once"]}
                for i in idx]
    return bad


def validate_rows(rows) -> list:
    """The batch, normalised, or CrosswalkRefused(400) naming EVERY bad row.

    Refused whole: skipping a bad row (as the platform endpoint once did) adds a table
    the preparer believes complete with a hole in it. An unknown key is refused too, so
    a misspelt `partial` cannot turn a qualified row into a clean correspondence, and so
    is a pair given twice with different `partial` or `note`, for the same reason.
    """
    shape = "a JSON array of {from_code, to_code, partial?, note?} objects"
    if not isinstance(rows, list) or not rows:
        raise CrosswalkRefused(400, f"body must be {shape}, with at least one row")
    if len(rows) > MAX_ROWS_PER_BATCH:
        raise CrosswalkRefused(400, f"at most {MAX_ROWS_PER_BATCH} rows per request; "
                                    f"this one has {len(rows)} — send them in batches",
                               max_rows=MAX_ROWS_PER_BATCH, rows=len(rows))
    bad, valid = [], []
    for i, m in enumerate(rows):
        if not isinstance(m, dict):
            bad.append({"index": i, "problems": ["row must be a JSON object"]})
            continue
        problems = [p for p in (_code_problem("from_code", m.get("from_code")),
                                _code_problem("to_code", m.get("to_code"))) if p]
        partial = m.get("partial")
        if partial is not None and not isinstance(partial, bool):
            problems.append("partial must be true or false")
        note, note_problem = _note(m.get("note"))
        if note_problem:
            problems.append(note_problem)
        unknown = sorted(str(k) for k in set(m) - ROW_KEYS)
        if unknown:
            problems.append(f"unknown keys {unknown}; a row carries only "
                            f"{sorted(ROW_KEYS)}")
        if problems:
            bad.append({"index": i, "problems": problems})
            continue
        valid.append((i, {"from_code": _norm(m["from_code"]), "to_code": _norm(m["to_code"]),
                          "partial": bool(partial), "note": note}))
    bad = sorted(bad + _contradictory_repeats(valid), key=lambda b: b["index"])
    if bad:
        raise CrosswalkRefused(
            400, f"{len(bad)} of {len(rows)} rows are malformed (first at index "
                 f"{bad[0]['index']}: {'; '.join(bad[0]['problems'])}); nothing was added",
            bad_rows=bad[:100], bad_row_count=len(bad))
    return [r for _, r in valid]


def insert_rows(db: Session, xw: Crosswalk, rows: list, *, now: str,
                actor: Optional[str] = None, actor_user_id: Optional[int] = None) -> dict:
    """Add the validated rows the table does not already hold; report the rest. Commits.

    A row with the same (from_code, to_code) as one in the table is ALREADY PRESENT and the
    stored row is left as it is, `partial` and `note` included: rows are add-only.
    """
    codes = sorted({r["from_code"] for r in rows})
    held = set()
    for i in range(0, len(codes), 500):          # SQLite's variable limit
        held |= set(db.query(CrosswalkMapping.from_code, CrosswalkMapping.to_code).filter(
            CrosswalkMapping.crosswalk_id == xw.id,
            CrosswalkMapping.from_code.in_(codes[i:i + 500])).all())
    added, present, repeated, seen = 0, [], [], set()
    for r in rows:
        key = (r["from_code"], r["to_code"])
        pair = {"from_code": key[0], "to_code": key[1]}
        if key in held:
            present.append(pair)
        elif key in seen:
            repeated.append(pair)
        else:
            seen.add(key)
            db.add(CrosswalkMapping(crosswalk_id=xw.id, from_code=key[0], to_code=key[1],
                                    partial=r["partial"], note=r["note"], actor=actor,
                                    actor_user_id=actor_user_id, created_at=now))
            added += 1
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise CrosswalkRefused(
            409, "another request added some of these rows at the same moment; nothing "
                 "from this batch was added. Send it again: rows now in the table are "
                 "reported as already present")
    return {
        "crosswalk_id": xw.id, "table_version": xw.table_version,
        "added": added, "already_present": present, "repeated_in_batch": repeated,
        # Only about rows already present: a pair repeated within the batch was refused
        # unless its repeats were identical, and is reported in `repeated_in_batch`.
        "note": ("Rows are add-only: one already present was left exactly as stored. To "
                 "change a mapping, register a new table version.")
        if present else None,
    }


# --- the tenant's own tables ------------------------------------------------------------

def _text(value, name: str, limit: int, required: bool,
          kind: str = "label") -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise CrosswalkRefused(400, f"{name} is required")
        return None
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise CrosswalkRefused(400, f"{name} must be at most {limit} characters")
    problem = _unprintable_problem(name, value.strip(), kind)
    if problem:
        raise CrosswalkRefused(400, problem)
    return value.strip()


def version_text(value) -> str:
    """A table_version as register_own stores it, or CrosswalkRefused: the one rule for a
    version an organisation's table can be registered at, which the gap also applies to
    the version a hop no table answered was pinned to (crosswalk_answerable)."""
    return _text(value, "table_version", MAX_LABEL_LENGTH, True, "code")


def _own(db: Session, org_id: int, crosswalk_id: int) -> Crosswalk:
    """This organisation's table, or 404 — the same 404 whether the id is unknown, a
    platform table or another tenant's, so no table's existence is disclosed."""
    xw = db.query(Crosswalk).filter(Crosswalk.id == crosswalk_id,
                                    Crosswalk.organisation_id == org_id).first()
    if xw is None:
        raise CrosswalkRefused(404, "crosswalk not found for this organisation")
    return xw


def _table_view(xw: Crosswalk) -> dict:
    return {**safe_row({c.name: getattr(xw, c.name) for c in Crosswalk.__table__.columns}),
            "owner": OWNER_ORGANISATION if xw.organisation_id is not None
            else OWNER_PLATFORM}


def register_own(db: Session, org_id: int, *, from_scheme, to_scheme, source,
                 table_version, licence=None, url=None, actor: str,
                 actor_user_id: Optional[int], now: str) -> dict:
    """Register a version of this organisation's chart-of-accounts table."""
    a, b = _norm(from_scheme), _norm(to_scheme)
    if a != TENANT_FROM_SCHEME:
        raise CrosswalkRefused(
            400, f"an organisation registers only its own chart of accounts: from_scheme "
                 f"must be {TENANT_FROM_SCHEME}, not {a or 'empty'}. A concordance between "
                 f"published schemes is platform reference data (POST /crosswalks, "
                 f"platform operator only)", from_scheme=a)
    if b not in SCHEMES or b == a:
        raise CrosswalkRefused(400, f"to_scheme must be one of "
                                    f"{[s for s in SCHEMES if s != a]}", to_scheme=b)
    source = _text(source, "source", MAX_LABEL_LENGTH, True)
    version = version_text(table_version)
    licence = _text(licence, "licence", MAX_LABEL_LENGTH, False)
    url = _text(url, "url", MAX_URL_LENGTH, False, "code")

    def _existing():
        return db.query(Crosswalk).filter(
            Crosswalk.organisation_id == org_id, Crosswalk.from_scheme == a,
            Crosswalk.to_scheme == b, Crosswalk.table_version == version).first()
    held = _existing()
    if held is None:
        verdict = hop_family_verdict(a, b)
        db.add(Crosswalk(organisation_id=org_id, from_scheme=a, to_scheme=b,
                         source=source, table_version=version, licence=licence, url=url,
                         uncitable=bool(verdict["uncitable"]), created_at=now,
                         actor=actor, actor_user_id=actor_user_id))
        try:
            db.commit()
        except IntegrityError:                  # registered concurrently: same answer
            db.rollback()
            held = _existing()
            if held is None:
                raise
        else:
            return {"registered": True, **_table_view(_existing()),
                    "uncitable_reason": verdict["reason"],
                    "known_quality": verdict["known_quality"]}
    if held.retired_at is not None:
        raise CrosswalkRefused(
            409, f"this organisation's version {version!r} of this table was retired at "
                 f"{held.retired_at}: a retired version is not registered again. Register "
                 f"a new table_version", crosswalk=_table_view(held))
    return {"registered": False, "idempotent": True, **_table_view(held),
            "reason": "this organisation already has this table version; rows are added "
                      "to it with POST /crosswalks/own/{id}/mappings"}


def add_own_mappings(db: Session, org_id: int, crosswalk_id: int, rows, *, actor: str,
                     actor_user_id: Optional[int], now: str) -> dict:
    """Add rows to one of this organisation's tables. 404 before any validation, so a
    malformed body cannot be used to probe for another tenant's table id."""
    xw = _own(db, org_id, crosswalk_id)
    xw_id = xw.id
    if xw.retired_at is not None:
        raise _takes_no_rows(xw_id, xw.retired_at)
    batch = validate_rows(rows)
    # The check above and the insert are separate statements, and a retirement can
    # commit between them; the rows then landed in a retired table with a 200. This
    # conditional no-op UPDATE repeats the check in the inserting transaction, right
    # before the inserts: on SQLite it takes the write lock, and on PostgreSQL it
    # row-locks against retire_own's conditional UPDATE and re-reads retired_at once a
    # concurrent retirement commits. Either the rows go in while the table is live, or
    # the retirement came first and this is the same 409 as above. After validation, so
    # the lock is not held while a large batch is checked. It assigns retired_at, not
    # the id, because an UPDATE of the key makes SQLite scan every row of the table for
    # its foreign key.
    live = db.query(Crosswalk).filter(
        Crosswalk.id == xw_id, Crosswalk.organisation_id == org_id,
        Crosswalk.retired_at.is_(None)).update(
        {Crosswalk.retired_at: Crosswalk.retired_at}, synchronize_session=False)
    if live != 1:
        db.rollback()
        when = db.query(Crosswalk.retired_at).filter(Crosswalk.id == xw_id).scalar()
        if when is None:                        # deleted meanwhile, with its organisation
            raise CrosswalkRefused(404, "crosswalk not found for this organisation")
        raise _takes_no_rows(xw_id, when)
    return insert_rows(db, xw, batch, now=now, actor=actor, actor_user_id=actor_user_id)


def _takes_no_rows(crosswalk_id: int, retired_at: str) -> CrosswalkRefused:
    return CrosswalkRefused(
        409, f"this table was retired at {retired_at} and takes no more rows: nothing "
             f"was added. Add them to a live version, or register a new one",
        crosswalk_id=crosswalk_id, retired_at=retired_at)


def retire_own(db: Session, org_id: int, crosswalk_id: int, *, reason, actor: str,
               actor_user_id: Optional[int], now: str) -> dict:
    """Withdraw one of this organisation's tables from resolution, saying why. Returns
    the table, and which version an unpinned hop for its pair resolves against now
    (None: every version is retired, so such a hop is unresolved). Retiring a table
    already retired changes nothing and says when it was."""
    xw = _own(db, org_id, crosswalk_id)
    reason = _text(reason, "reason", MAX_NOTE_LENGTH, True, "prose")
    # Conditional, so of two concurrent retirements exactly one is recorded, and the
    # other reports the first's when, who and why rather than overwriting them.
    retired = db.query(Crosswalk).filter(
        Crosswalk.id == xw.id, Crosswalk.retired_at.is_(None)).update(
        {Crosswalk.retired_at: now, Crosswalk.retirement_reason: reason,
         Crosswalk.retired_actor: actor, Crosswalk.retired_actor_user_id: actor_user_id},
        synchronize_session=False) == 1
    db.commit()
    db.refresh(xw)
    live, _, why = select_table(db, xw.from_scheme, xw.to_scheme, None, org_id)
    return {"retired": retired, **({} if retired else {"idempotent": True}),
            "crosswalk": _table_view(xw),
            "unpinned_hops_now_resolve_against": None if live is None else
            {"id": live.id, "table_version": live.table_version},
            "unpinned_hops_now_unresolved_because": why,
            "frozen_runs": "unchanged: each frozen line keeps the table and rows it was "
                           "calculated with"}


def own_table(db: Session, org_id: int, crosswalk_id: int, limit: int,
              offset: int) -> dict:
    """One of this organisation's tables with a page of its rows, oldest first."""
    xw = _own(db, org_id, crosswalk_id)
    q = db.query(CrosswalkMapping).filter(CrosswalkMapping.crosswalk_id == xw.id) \
        .order_by(CrosswalkMapping.id)
    page = paginate(q, limit, offset)
    cols = CrosswalkMapping.__table__.columns
    return {
        "crosswalk": _table_view(xw),
        "mappings": [safe_row({c.name: getattr(m, c.name) for c in cols})
                     for m in page["rows"]],
        "total_matched": page["total_matched"], "limit": limit, "offset": offset,
        "has_more": page["has_more"],
        "next_offset": page["next_offset"] if page["has_more"] else None,
    }
