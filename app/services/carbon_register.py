"""The carbon credit register and the removals ledger: each record held once, and a record
entered by mistake voided, with who, when and why, instead of living forever.

HELD ONCE. A registry serial is one credit however it is typed (credit_identity), so the
database keys it once over the live entries, across organisations: the first registrant
holds it, and a second is told so (409), by credit id when it is the organisation's own
and without naming the holder when it is another's. A credit with no serial, and a
removal record, are identified by the fields they were sent with, per organisation, so a
replayed POST is a 409 naming the record already there and what to do instead.

VOIDED, NEVER DELETED. `void_credit` and `void_removal` stamp the row (voided_at,
void_reason, voided_actor, voided_actor_user_id) and it stays listed. A void is final.

  * A voided removal is in no run from then on (services/calc.py, services/removals.py).
    A run that froze it no longer matches the ledger, so its removals statement is
    blocked (R5) until the run is recomputed; the void names those runs. A removal that a
    live reversal names is voided only after the reversal, and no reversal may name a
    voided removal.
  * A voided credit counts toward no claim and holds no serial, so its true holder can
    register it. What a void does NOT do is un-retire: a retirement happened at the
    registry and is not undone by correcting our record of it, so `retired` and
    `retirement_date` stay, and the run the entry was applied to moves from
    `applied_to_run_id` (what neutrality and ESRS E1-7 count) to
    `voided_applied_to_run_id`. A voided entry is never retired.

Free of HTTP: `RegisterRefused` carries the status, the sentence and the structure the
caller acts on.
"""
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (CalculationRun, CarbonCredit, RemovalRecord, ReportingPeriod,
                      RunRemovalLine)
from . import credit_identity as ident
from .crosswalk_chain import too_long
from .tenant_ids import own_row

MAX_REASON_CHARS = 2000
# How often a void is begun again after a reversal of its removal was recorded meanwhile.
_TRIES = 5
_VOID = ("voided_at", "void_reason", "voided_actor", "voided_actor_user_id")
CREDIT_VIEW = ("id", "registry", "serial_number", "registry_key", "serial_key",
               "project_id", "vintage_year", "quantity_tco2e", "credit_type", "ccp_approved",
               "vcmi_claim", "retired", "retirement_date", "applied_to_run_id") + _VOID + (
               "voided_applied_to_run_id",)
REMOVAL_VIEW = ("id", "reporting_period_id", "record_kind", "reverses_record_id",
                "stands_for_record_id", "removal_category", "method", "scope", "quantity_tco2e",
                "as_of_date") + _VOID


class RegisterRefused(Exception):
    def __init__(self, status: int, detail: str, **context):
        super().__init__(detail)
        self.status, self.detail, self.context = status, detail, context


def _view(row, names) -> dict:
    return {n: getattr(row, n) for n in names}


def valid_reason(reason: Optional[str], what: str, blank: Optional[str] = None) -> str:
    """The reason to store, or 400: `blank` is what to say when none was given."""
    why = (reason or "").strip()
    if not why:
        raise RegisterRefused(400, blank or (
            f"reason is required, in the JSON body: say why the {what} was entered in "
            f"error. A void is kept on the record with who made it and when, and the "
            f"record stays listed"))
    if len(why) > MAX_REASON_CHARS or any(ord(c) < 32 and c not in "\t\n\r" for c in why):
        raise RegisterRefused(400, f"reason must be at most {MAX_REASON_CHARS} characters "
                                   f"with no control characters")
    return why


def void_stamp(model, values: dict, reason: str, actor: str, actor_user_id: Optional[int],
               now: str) -> dict:
    return {getattr(model, k): v for k, v in {
        "voided_at": now, "void_reason": reason, "voided_actor": actor,
        "voided_actor_user_id": actor_user_id, **values}.items()}


def _final(kind: str, row) -> RegisterRefused:
    return RegisterRefused(409, f"{kind} {row.id} was voided at {row.voided_at}, and a void "
                                f"is final: nothing was changed", voided_at=row.voided_at)


# --- credits ---------------------------------------------------------------------------------

def add_credit(db: Session, org_id: int, *, registry: str, project_id: Optional[str],
               serial_number: Optional[str], vintage_year: Optional[int],
               quantity_tco2e: float, credit_type: str, ccp_approved: bool,
               vcmi_claim: Optional[str], now: str) -> CarbonCredit:
    """Register a credit, its registry and serial as entered less surrounding whitespace
    (a serial with nothing to compare, blank or invisible, is none). 400 for one over 255
    characters as compared: the unique index holds the keys, and folding can lengthen a
    key (U+FDFA is one character entered, 18 compared). 409 if it is already held."""
    shown = (registry or "").strip()
    if ident.identity_key(shown) is None:
        raise RegisterRefused(400, "registry is required: the registry that issued the "
                                   "credit (verra, gold_standard, puro, ...), not blank")
    serial = (serial_number or "").strip()
    serial = serial if ident.identity_key(serial) is not None else None
    for name, text in (("registry", shown), ("serial_number", serial)):
        long = too_long(name, ident.identity_key(text) or "", read_as=(
            " as it is compared (Unicode NFKC, without case)"))
        if long:
            raise RegisterRefused(400, long)
    c = CarbonCredit(organisation_id=org_id, registry=shown, project_id=project_id,
                     serial_number=serial, vintage_year=vintage_year,
                     quantity_tco2e=quantity_tco2e, credit_type=credit_type,
                     ccp_approved=ccp_approved, vcmi_claim=vcmi_claim, created_at=now)
    if c.serial_key is None:
        c.submission_hash = ident.credit_hash_of(c)
    keys = (c.registry_key, c.serial_key, c.submission_hash)
    db.add(c)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _credit_held(db, org_id, shown, serial, *keys)
    db.refresh(c)
    return c


def _voided_since(kind: str) -> RegisterRefused:
    # The live entry the write collided with left the live set before it could be named.
    return RegisterRefused(409, f"this {kind} repeated a live entry when it was sent, so "
                                f"nothing was added; that entry has been voided since, so "
                                f"it may be sent again")


def _credit_held(db, org_id, registry, serial, reg_key, ser_key, h) -> RegisterRefused:
    live = db.query(CarbonCredit).filter(CarbonCredit.voided_at.is_(None))
    if ser_key is not None:
        other = live.filter(CarbonCredit.registry_key == reg_key,
                            CarbonCredit.serial_key == ser_key).first()
        if other is None:
            return _voided_since("credit")
        if other.organisation_id == org_id:
            return RegisterRefused(409, (
                f"registry {registry!r} serial {serial!r} is already held by this "
                f"organisation, as credit id {other.id} (registry {other.registry!r} "
                f"serial {other.serial_number!r}): a registry serial is one credit however "
                f"it is typed, so nothing was added"), credit_id=other.id)
        return RegisterRefused(409, (
            f"a credit with registry {registry!r} serial {serial!r} is already registered "
            f"(compared without case, invisible characters or extra whitespace): a "
            f"registry serial is one credit, held once, so nothing was added"))
    other = live.filter(CarbonCredit.organisation_id == org_id,
                        CarbonCredit.submission_hash == h).first()
    if other is None:
        return _voided_since("credit")
    cid = other.id
    return RegisterRefused(409, (
        f"this credit is already registered, as credit id {cid}, with every field it was "
        f"sent with and no serial, so nothing was added. A credit is told apart by its "
        f"registry serial: send serial_number, from the registry's issuance record. If "
        f"this is a second holding of the same project, vintage and quantity, record the "
        f"two as one: void credit id {cid} (POST /credits/{cid}/void) and send their "
        f"combined quantity"), credit_id=cid)


def retire_credit(db: Session, org_id: int, credit_id: int, run_id: int, now: str) -> dict:
    c = own_row(db, org_id, CarbonCredit, credit_id)
    if c is None:
        raise RegisterRefused(404, "credit not found for this organisation")
    run = own_row(db, org_id, CalculationRun, run_id)
    if run is None:
        raise RegisterRefused(404, "run_id not found for this organisation")
    if c.voided_at is None and not c.retired:
        # Conditional, so a void or a retirement made meanwhile is never overwritten.
        if db.query(CarbonCredit).filter(
                CarbonCredit.id == c.id, CarbonCredit.voided_at.is_(None),
                CarbonCredit.retired.isnot(True)).update(
                {CarbonCredit.retired: True, CarbonCredit.retirement_date: now,
                 CarbonCredit.applied_to_run_id: run_id}, synchronize_session=False) == 1:
            db.commit()
            return {"id": c.id, "retired": True, "applied_to_run_id": run_id}
        db.rollback()
        db.refresh(c)
    if c.voided_at is not None:
        raise RegisterRefused(409, (
            f"credit {c.id} was voided at {c.voided_at}: a voided entry counts toward no "
            f"claim and is never retired. If the credit is genuinely held, register it "
            f"again (POST /credits) and retire that entry"), voided_at=c.voided_at)
    # Imported here: restatement reads this module.
    from .restatement import counts_there_too
    held_for = db.query(CalculationRun.reporting_period_id).filter(
        CalculationRun.id == c.applied_to_run_id).scalar()
    raise RegisterRefused(409, "credit already retired" + counts_there_too(
        db, held_for, run.reporting_period_id, (
            f"the credit counts toward a claim over run {run_id} as it does toward one over "
            f"run {c.applied_to_run_id}")))


def void_credit(db: Session, org_id: int, credit_id: int, *, reason: Optional[str],
                actor: str, actor_user_id: Optional[int], now: str) -> dict:
    c = own_row(db, org_id, CarbonCredit, credit_id)
    if c is None:
        raise RegisterRefused(404, "credit not found for this organisation")
    why = valid_reason(reason, "credit")
    if c.voided_at is None and db.query(CarbonCredit).filter(
            CarbonCredit.id == c.id, CarbonCredit.voided_at.is_(None)).update(
            void_stamp(CarbonCredit, {
                "voided_applied_to_run_id": CarbonCredit.applied_to_run_id,
                "applied_to_run_id": None}, why, actor, actor_user_id, now),
            synchronize_session=False) == 1:
        db.commit()
        db.refresh(c)
        return {"voided": True, "credit": _view(c, CREDIT_VIEW),
                "run_no_longer_counting_it": c.voided_applied_to_run_id,
                "note": ("The entry stays listed, voided. It counts toward no claim and "
                         "holds no serial, so the credit's true holder can register it. A "
                         "retirement stays recorded: a void corrects this register, not "
                         "the registry.")}
    db.rollback()
    db.refresh(c)
    raise _final("credit", c)


# --- removals --------------------------------------------------------------------------------

def add_removal(db: Session, org_id: int, fields: dict, now: str,
                stands_for: Optional[int] = None) -> RemovalRecord:
    """Record a removal whose fields are validated and whose ids are the organisation's
    own. 409 if a live record has every identity field it was sent with, or if the entity
    it is attributed to is withdrawn: a run would count it whole, at no entity's share.

    `stands_for` is the filed record it stands for in the period that restates it
    (removal_answers.say_standing, which refuses one it cannot stand for): both or neither is
    written, under the organisation's lock."""
    if fields.get("entity_id") is not None:
        from .entity_corrections import attributable      # which imports this module
        attributable(db, org_id, fields["entity_id"])
    reversed_id = fields.get("reverses_record_id")
    _refuse_a_voided(db, reversed_id, lock=False)     # before the organisation's lock is held
    r = RemovalRecord(organisation_id=org_id, created_at=now, **fields)
    r.submission_hash = ident.removal_hash_of(r)
    r.joined = []
    try:
        if stands_for is None:
            db.add(r)
            db.flush()
        else:
            r.joined = _add_standing(db, r, stands_for)
        _refuse_a_voided(db, reversed_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _removal_held(db, org_id, ident.removal_submission_hash(org_id, fields))
    db.refresh(r)
    return r


def _refuse_a_voided(db: Session, reversed_id: Optional[int], lock: bool = True) -> None:
    """RegisterRefused (409) where the removal a reversal names is voided. Asked again once the
    reversal is written: the row is locked against a void until that is committed, and a void
    that came first is waited for and seen (`void_removal` looks again likewise)."""
    if reversed_id is None:
        return
    look = db.query(RemovalRecord).filter(RemovalRecord.id == reversed_id).populate_existing()
    target = (look.with_for_update(read=True) if lock else look).first()
    if target is not None and target.voided_at is not None:
        when = target.voided_at
        db.rollback()
        raise RegisterRefused(409, (
            f"removal record {reversed_id} was voided at {when}: a reversal re-emits a removal "
            f"still in the ledger, so nothing was added"), voided_at=when)


def _add_standing(db: Session, r: RemovalRecord, stands_for: int) -> list:
    """Adds `r`, says what it stands for, and returns what it is besides
    (`removal_answers.say_standing`)."""
    from ..database import lock_organisation
    from .removal_answers import say_standing             # which imports this module
    from .restatement import restated_periods
    period = r.reporting_period_id and db.get(ReportingPeriod, r.reporting_period_id)
    if period is None:
        raise RegisterRefused(400, (
            f"stands_for_record_id={stands_for} needs the reporting_period_id of the period "
            f"that restates the filed year record {stands_for} is of. Nothing was added"))
    lock_organisation(db, r.organisation_id)
    db.add(r)
    db.flush()
    return say_standing(
        db, [db.get(ReportingPeriod, i) for i in restated_periods(db, period.id)],
        period, [(stands_for, r.id)], made=r)[0]


def taken_for(db: Session, r: RemovalRecord) -> str:
    """The sentence that says which filed removal `r`, just recorded in the period that restates
    that one's, was taken for by its fields alone, or is besides the one it was said to stand
    for; "" for none."""
    from .removal_answers import joined_notes             # which import this module
    from .removal_years import told_by_their_fields
    if r.joined:
        return " " + " ".join(joined_notes(r.joined, (
            "say so by POST /removals/carry?from_reporting_period_id={was.reporting_period_id}"
            "&reporting_period_id={here.reporting_period_id}&stands_for={was.id}:{here.id}"
            "&instead=true")))
    was = told_by_their_fields(db, r).get(r.id)
    return "" if was is None else (
        f" It states what record {was.id} of reporting period {was.reporting_period_id} does, so "
        f"it is taken for that removal, which is not carried then. If it is another, void it "
        f"(POST /removals/{r.id}/void) and record it with what tells the two apart (its "
        f"as_of_date, entity_id or storage_medium).")


def _removal_held(db, org_id: int, h: str) -> RegisterRefused:
    other = db.query(RemovalRecord).filter(
        RemovalRecord.organisation_id == org_id, RemovalRecord.submission_hash == h,
        RemovalRecord.voided_at.is_(None)).first()
    if other is None:
        return _voided_since("removal")
    rid = other.id
    return RegisterRefused(409, (
        f"this removal is already recorded, as removal record {rid}: every field it was "
        f"sent with matches (the prose of monitoring_method and reversal_accounting aside), "
        f"so nothing was added. If it was sent twice, nothing more is needed. If removal "
        f"record {rid} is wrong, void it (POST /removals/{rid}/void) and send this one "
        f"again. If this is a second removal alike in every figure, send it with what tells "
        f"it apart (its as_of_date, entity_id or storage_medium), or void {rid} and record "
        f"one removal of the two quantities combined"), removal_id=rid)


def _reversals(db: Session, r: RemovalRecord) -> tuple:
    """The live reversals of `r`: (those of its own period, whichever year's record of the
    removal they name, those of others)."""
    from .removal_years import lost_of                    # which imports this module
    live = db.query(RemovalRecord).filter(
        RemovalRecord.reverses_record_id == r.id, RemovalRecord.voided_at.is_(None)).order_by(
        RemovalRecord.id).all()
    own = [x for x in live if x.reporting_period_id == r.reporting_period_id]
    return own + lost_of(db, r), [x for x in live if x not in own]


def void_calls(db: Session, r: RemovalRecord) -> str:
    """The calls that void `r` and are taken in this order: another period's reversals of it
    first, and those of its own with it."""
    own, others = _reversals(db, r)
    return ", then ".join([*(f"POST /removals/{x.id}/void" for x in others),
                           f"POST /removals/{r.id}/void" + "?with_reversals=true" * bool(own)])


def _still_reversed(r: RemovalRecord, own: list, others: list) -> RegisterRefused:
    """The refusal to void a removal and leave what re-emits it. A reversal of its own period
    goes with it, in one call: voided by itself it says that this was never lost. One of
    another period is that year's loss, and stays one of whichever record takes its place."""
    said = [f"removal record {r.id} is reversed by live record(s) "
            f"{', '.join(str(x.id) for x in [*own, *others])}: a reversal re-emits the removal "
            f"it names, so nothing was changed"]
    for x in others:
        said.append(
            f"Record {x.id} is of "
            + (f"reporting period {x.reporting_period_id}" if x.reporting_period_id else
               "no reporting period")
            + f": void it first (POST /removals/{x.id}/void) and, if that loss is real, record "
              f"it again as of the record that takes the place of this one (POST /removals with "
              f"every field it had, but reverses_record_id=<that record's id>)")
    if own:
        said.append(f"{'Then void' if others else 'Void'} the removal with its reversals (POST "
                    f"/removals/{r.id}/void?with_reversals=true). One that was never lost is "
                    f"voided by itself before that (POST /removals/{own[0].id}/void)")
    return RegisterRefused(409, ". ".join(said), reversed_by=[x.id for x in [*own, *others]])


def void_removal(db: Session, org_id: int, removal_id: int, *, reason: Optional[str],
                 actor: str, actor_user_id: Optional[int], now: str,
                 with_reversals: bool = False) -> dict:
    r = own_row(db, org_id, RemovalRecord, removal_id)
    if r is None:
        raise RegisterRefused(404, "removal record not found for this organisation")
    why = valid_reason(reason, "removal")
    from .removal_years import told_by_their_fields       # which imports this module
    for _ in range(_TRIES):
        along, others = _reversals(db, r)
        if r.voided_at is not None:
            raise _final("removal record", r)
        if others or (along and not with_reversals):
            raise _still_reversed(r, along, others)
        ids, taken = [r.id, *(x.id for x in along)], told_by_their_fields(db, r, *along)
        done = db.query(RemovalRecord).filter(
            RemovalRecord.id.in_(ids), RemovalRecord.voided_at.is_(None)).update(
            void_stamp(RemovalRecord, {}, why, actor, actor_user_id, now),
            synchronize_session=False) == len(ids)
        # One of them voided meanwhile, or a reversal recorded since they were read, which no
        # void of its removal may leave: read them again.
        if not done or any(_reversals(db, r)):
            db.rollback()
            db.refresh(r)
            continue
        db.commit()
        db.refresh(r)
        froze = sorted({run_id for (run_id,) in db.query(RunRemovalLine.run_id).filter(
            RunRemovalLine.removal_record_id.in_(ids))})
        still, said = _still_counted(db, r)
        said += _stood_for(db, r, along, taken)
        return {"voided": True, "removal": _view(r, REMOVAL_VIEW), "voided_with_it": ids[1:],
                "runs_that_froze_it": froze, "still_counted": still,
                "note": ("The record stays listed, voided, and no run counts it from now "
                         "on. Each run that froze it no longer matches the ledger, so its "
                         "removals statement is blocked until it is recomputed (POST "
                         "/calculate/run)." + said)}
    raise RegisterRefused(409, (
        f"reversals of removal record {r.id} were being recorded or voided at the same moment, "
        f"so nothing was changed: send the call again"))


def _stood_for(db: Session, r: RemovalRecord, along: list, taken: dict) -> str:
    """The sentences that say what became of `along`, the reversals voided with `r`; which filed
    removal its open period is asked for no more, and what to send where another record is that
    one: a copy is voided for either; or which it was only `taken` for, and is asked for; and
    which filed records the reader made one with it, for the void says the same of those."""
    from .removal_years import stood_for, tied_to         # which imports this module
    was, now, lost = stood_for(db, r, along, taken)
    ties = tied_to(db, r, taken.get(r.id)) if was or r.id in taken else []
    if was and not r.carried and now is None:
        ties.append((r, was))
    if ties:
        of = ties[0][0] if ties[0][0] is not r else was
        tied = " " + ", and ".join(
            f"{'Record' if n == 0 else 'record'} {x.id} was said to be record {y.id} of reporting "
            f"period {y.reporting_period_id}" for n, (x, y) in enumerate(ties)) + (
            f": the void leaves that so. If it was wrong, take it back by POST /removals/carry?"
            f"from_reporting_period_id={of.reporting_period_id}&reporting_period_id="
            f"{r.reporting_period_id}&stands_for={of.id}:{of.id}&instead=true, and what is then "
            f"lacking is asked for again.")
    else:
        tied = ""
    said = "".join(
        f" Reversal record {x.id} was voided with it and re-emits nothing now: if another record "
        f"takes the place of this one and lost the same, record it again as of that (POST "
        f"/removals with every field it had, but reverses_record_id=<that record's id>"
        + (f"&stands_for_record_id={of.id}" if of else "") + ")." for x, of in lost)
    if only := taken.get(r.id):
        said += (f" It was taken for record {only.id} of reporting period "
                 f"{only.reporting_period_id} by its fields alone, so this says nothing of that "
                 f"one, which this period is asked for. If that is the one there was none of, "
                 f"carry it over (POST /removals/carry?from_reporting_period_id="
                 f"{only.reporting_period_id}&reporting_period_id={r.reporting_period_id}) and "
                 f"void the copy.")
    if was is None:
        return said + tied
    said += (f" It stood for record {was.id} of reporting period {was.reporting_period_id}, which "
             f"is frozen: ")
    if now is not None:
        said += f"record {now.id}, which states the same as that, is taken for it now"
    elif r.record_kind == "reversal":
        return said + "this period is asked for it no more." + tied
    else:
        said += "this period is asked for neither that nor a reversal of it any more"
    return said + (
        f". If another record, of this period or of "
        f"one filed since, is that removal put right, say so (POST /removals/carry?"
        f"from_reporting_period_id={was.reporting_period_id}&reporting_period_id="
        f"{r.reporting_period_id}&stands_for={was.id}:<its id>): what was lost of it is then "
        f"carried again too.") + tied


def _still_counted(db: Session, r: RemovalRecord) -> tuple:
    """The records that go on counting the removal `r` was of, in the periods that restate its
    own, and the sentences that say so: each with the calls that void it (`void_calls`)."""
    from .removal_years import still_counted              # which imports this module
    still, said = [], ""
    for c in still_counted(db, r):
        still.append({"reporting_period_id": c.reporting_period_id, "id": c.id,
                      "reversed_by": sorted(x.id for of in _reversals(db, c) for x in of)})
        said += (f" Reporting period {c.reporting_period_id} restates this one and still "
                 f"counts it, as record {c.id}: if it is no removal there either, void that "
                 f"record too ({void_calls(db, c)}).")
    return still, said
