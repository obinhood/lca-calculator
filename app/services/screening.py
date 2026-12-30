"""Pre-calculation screening: an assurance-grade exception register.

Every carbon platform advertises "anomaly detection". The differentiator is not
better outlier maths — it is that each finding carries a stated EXPECTATION, a
stated THRESHOLD, and an auditable DISPOSITION, because that is what an assuror
actually tests. PCAOB Staff Audit Practice Alert No. 11 is blunt about the
alternative: "Verifying that a review was signed off provides little or no
evidence by itself about the control's effectiveness."

So this is built as the MISSTATEMENT LEDGER that ISAE 3410 (paras 50-56) and
ISSA 5000 (paras 153-161) require a practitioner to assemble by hand. ISSA 5000
para 161 requires the engagement file to contain "all misstatements accumulated
during the engagement, other than those that are clearly trivial ... and whether
they have been corrected". Every finding therefore carries a quantified effect,
a correction-or-acceptance decision, and a running total of UNCORRECTED effect
against materiality.

WHAT THIS DELIBERATELY DOES NOT DO, AND WHY
The obvious check — the GHG Protocol Corporate Standard chapter 7 rule that
"changes of over 10 percent from year to year may warrant further
investigation" — is NOT implemented, because this schema cannot support it
honestly. ActivityRecord carries no series identifier: no metering point, site,
asset or account. Two physically distinct sites are indistinguishable rows, and
the platform's own demo data proves it — HQ and workshop electricity share
category, subcategory, unit, geography and entity, and differ only in a free-text
description. Any series key built from the available columns would merge them and
report their sum as one trend, so a real 40% jump at one site would vanish inside
a flat total, and a site opening would read as a data error. Worse, only
`activity_category` and `activity_unit` are frozen onto the line item, so a series
keyed on anything else would have to join live ActivityRecord — the exact
live-vs-frozen defect the report renderers exist to prevent. Period-over-period
screening needs a series identifier first, and the honest form of one is
DECLARED rather than inferred: a nullable preparer-supplied key that the engine
never writes back, exactly as `scope` and `ghgp_category` work, where NULL means
"not enrolled" and the screen reports the unenrolled share by name. That is a
schema change and its own piece of work; inventing the inference here would
produce precisely the confidently-wrong number this platform exists to avoid.

WHAT IT DOES DO is the deterministic layer, which needs no series identity and
which the literature agrees catches most real defects: non-physical values,
units outside the allow-list for a category, duplicate and overlapping rows, and
the unit-signature test. That last one is the highest-value check in the set —
where two otherwise-identical rows differ by a factor within tolerance of a known
conversion constant (1000, 3600, 293.1 ...), the diagnosis is near-certain and it
names the remedy, rather than handing a reviewer an unexplainable score.

NO STATISTICS ON RAW LEVELS. A classical z-score cannot do this job at all:
Shiffler (1988) proves max|z| = (n-1)/sqrt(n), so with twelve monthly points no
observation can ever exceed 3.175, and with ten or fewer nothing can exceed 3. A
three-sigma rule on a year of monthly data is not conservative, it is blind.
"""
import hashlib
import json
import math
from collections import defaultdict
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityFinding, ActivityRecord, EmissionFactor
from .activity_void import live as not_voided
from .finite import said_apart

# The version of the screening STATEMENT a run freezes, and of the ledger it carries. scr-v2
# (December 2026): duplicate groups cost every copy but one, one set of rows is accumulated
# once, a re-detected correction re-opens and an unmade one is counted, and a run freezes
# the screening pass its ledger was judged against (services/screening_rules.py,
# screening_pass.py). A run frozen at scr-v1 keeps its statement, and completeness() reads
# it exactly as before.
SCREENING_VERSION = "scr-v2"
# What a finding's KEY is hashed with. Deliberately not bumped with the statement: every
# key would change, every finding would be superseded and created again, and each
# disposition would be orphaned on the old row.
FINDING_KEY_VERSION = "scr-v1"

# ISAE 3410 A112 / ISSA 5000 A470: "clearly trivial" is NOT another expression for
# "not material" — trivial items are of a wholly different, smaller order of
# magnitude. 5% of the inventory is the customary materiality in GHG verification
# practice; the trivial floor sits an order of magnitude below it so the register
# does not drown in noise. A register full of trivia trains its reader to click
# through, which is worse than no register.
DEFAULT_MATERIALITY_PCT = 5.0
DEFAULT_TRIVIAL_FLOOR_PCT = 0.25

# Ratios that betray a unit error rather than a real change. Tolerance is +/-2%.
#
# NEAR-UNITY CONSTANTS ARE DELIBERATELY ABSENT, and this is the most important
# decision in the module. A first cut included 1.10231 (tonne<->US short ton),
# 1.60934 (mile<->km) and 2.20462 (kg<->lb). It then flagged a perfectly ordinary
# month-on-month move from 1,000 to 1,100 kWh as a probable unit error, because 1.1
# sits 0.2% from 1.10231. Ratios below about 3 are the ordinary weather-and-occupancy
# range of a metered series; a constant living in that range cannot distinguish a
# unit error from a normal month, and a check that fires on normal months trains its
# reader to click through — the precise failure ISAE 3410 A112 warns against.
#
# Severity is graded by how implausible an operational explanation is:
#   >= HIGH_CONFIDENCE_RATIO  -> a real change of this size is barely credible: high
#   below it                  -> a seasonal swing explains it too: medium, and the
#                                finding says so rather than asserting a diagnosis.
UNIT_SIGNATURES = {
    1000.0: "kWh<->MWh, g<->kg, kg<->tonne, L<->m3 (x1000)",
    3600.0: "kWh<->kJ, MWh<->MJ, GWh<->GJ",
    293.1: "kWh<->MMBtu",
    35.3147: "m3<->ft3",
    29.3: "kWh<->therm",
    3.78541: "US gallon<->litre",
    3.6: "kWh<->MJ",
}
UNIT_SIGNATURE_TOLERANCE = 0.02

# Below this the check is not run at all: no conversion constant this small can be
# told apart from ordinary operational variation.
MIN_DIAGNOSTIC_RATIO = 3.0
# At or above this, an operational explanation stops being credible and the match
# is treated as a diagnosis rather than a prompt.
HIGH_CONFIDENCE_RATIO = 10.0

# Units a category may legitimately be recorded in. A unit outside its category's
# list is not necessarily wrong — the list is not exhaustive across every industry
# — so this raises a finding for a human, never an automatic correction. Categories
# absent from the map are not screened on this check at all, which is reported as
# coverage rather than passed silently.
CATEGORY_UNIT_ALLOWLIST = {
    "electricity": {"kWh", "MWh", "GWh", "J", "MJ", "GJ"},
    "gas": {"kWh", "MWh", "m3", "MJ", "GJ", "therm"},
    "natural_gas": {"kWh", "MWh", "m3", "MJ", "GJ", "therm"},
    "diesel": {"L", "litre", "liter", "m3", "kg", "tonne", "kWh"},
    "petrol": {"L", "litre", "liter", "m3", "kg", "tonne", "kWh"},
    "gasoline": {"L", "litre", "liter", "m3", "kg", "tonne", "kWh"},
    "flight": {"km", "mile", "pkm"},
    "train": {"km", "mile", "pkm"},
    "car": {"km", "mile", "pkm"},
    "freight": {"tkm"},
    "waste": {"kg", "tonne", "t"},
    "water": {"m3", "L", "litre", "liter"},
}

# A category whose consumption cannot physically be zero for an operating site.
# Zero is still only informational — a genuinely vacant site reads zero — but it
# is worth a reviewer's glance.
METERED_CATEGORIES = {"electricity", "gas", "natural_gas", "water"}

SEVERITIES = ("blocking", "high", "medium", "informational")

CHECK_CODES = (
    "non_physical_quantity",
    "zero_on_metered_category",
    "missing_unit",
    "unit_not_allowed_for_category",
    "duplicate_row",
    "overlapping_coverage_window",
    "unit_signature",
)

# A closed vocabulary, so accepted findings stay queryable instead of decaying
# into free text nobody can aggregate.
DISPOSITION_REASON_CODES = (
    "genuine_operational_change",
    "corrected_at_source",
    "restated_prior_period",
    "unit_error_fixed",
    "boundary_change",
    "benchmark_not_applicable",
    "accepted_immaterial",
)

FINDING_STATUSES = ("open", "corrected", "accepted", "superseded")


def _norm(v) -> str:
    return (str(v).strip().lower() if v is not None else "")


def finding_key(check_code: str, activity_ids, detail: str = "") -> str:
    """A STABLE identity for a finding, so re-screening updates rather than duplicates.

    Keyed on the check and the activities it concerns — never on the detected
    time or a row id — so the same defect found twice is the same finding, and a
    disposition made last month still attaches to it.
    """
    ids = ",".join(str(i) for i in sorted(activity_ids))
    blob = f"{FINDING_KEY_VERSION}|{check_code}|{ids}|{detail}"
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def _effect_kg(db: Session, activity: ActivityRecord) -> Optional[float]:
    """The emissions at risk on this row, or None when it cannot be determined.

    None is not zero. A row with no factor bound, or an unconvertible unit, has an
    UNKNOWN effect, and the accumulated-uncorrected total must say so rather than
    quietly treating it as nil — an unquantified misstatement is exactly the kind
    an assuror most wants flagged.
    """
    if activity.factor_id is None or activity.quantity is None:
        return None
    if not isinstance(activity.quantity, (int, float)) or not math.isfinite(activity.quantity):
        return None
    factor = db.get(EmissionFactor, activity.factor_id)
    if factor is None or factor.value is None or not math.isfinite(factor.value):
        return None
    from .units import convert, UnitConversionError
    try:
        qty = convert(abs(activity.quantity), activity.unit, factor.unit)
    except UnitConversionError:
        return None
    effect = abs(qty * factor.value)
    # 1e308 L at 2.5 kg/L overflows: as undeterminable as an inf quantity, and summed into
    # the ledger's inventory it made every run's frozen materiality inf.
    return effect if math.isfinite(effect) else None


def _pct_of(total: float, pct: float) -> float:
    """pct % of total. Multiplied first, as it always was, so every result a float held is
    unchanged; divided first only where the product overflows (9e307 kg x 5.0), so a
    finite inventory has a finite materiality and the run that freezes it can be stored."""
    value = total * pct / 100.0
    return value if math.isfinite(value) or not math.isfinite(total) else total / 100.0 * pct


def _mk(check_code, severity, activity_ids, expectation, threshold, observed,
        detail_key=""):
    return {
        "check_code": check_code, "severity": severity,
        "activity_ids": sorted(activity_ids),
        "expectation": expectation, "threshold": threshold, "observed": observed,
        "finding_key": finding_key(check_code, activity_ids, detail_key),
    }


def _check_row_level(acts: list) -> list:
    """Deterministic per-row checks. No statistics, no expectation model."""
    out = []
    for a in acts:
        q = a.quantity
        if q is None or not isinstance(q, (int, float)) or not math.isfinite(q):
            out.append(_mk("non_physical_quantity", "blocking", [a.id],
                           "a finite numeric quantity",
                           "quantity is not None and math.isfinite(quantity)",
                           f"quantity={q!r}"))
            continue
        if q < 0:
            out.append(_mk("non_physical_quantity", "blocking", [a.id],
                           "consumption is non-negative",
                           "quantity >= 0", f"quantity={q}"))
            continue
        if q == 0 and _norm(a.category) in METERED_CATEGORIES:
            out.append(_mk("zero_on_metered_category", "informational", [a.id],
                           f"a metered {a.category} row usually carries non-zero "
                           f"consumption",
                           "quantity > 0 for a metered category",
                           "quantity=0 — confirm the site was genuinely vacant or "
                           "the meter genuinely read nil"))

        unit = (a.unit or "").strip()
        if not unit:
            out.append(_mk("missing_unit", "blocking", [a.id],
                           "every quantity carries a unit",
                           "unit is non-empty",
                           "unit is missing — units are never guessed, so this row "
                           f"will fail unit conversion. Void it (POST /activities/{a.id}/void, "
                           "with a reason) and upload it with its unit (POST "
                           "/activities/upload_csv)"))
            continue

        allowed = CATEGORY_UNIT_ALLOWLIST.get(_norm(a.category))
        if allowed and unit not in allowed:
            out.append(_mk("unit_not_allowed_for_category", "high", [a.id],
                           f"{a.category} is normally recorded in one of "
                           f"{sorted(allowed)}",
                           "unit in the category allow-list",
                           f"unit={unit!r} — gas billed in kWh versus m3 is a silent "
                           f"order-of-magnitude difference, so this is raised for a "
                           f"human rather than converted"))
    return out


def _row_signature(a: ActivityRecord) -> tuple:
    """Everything that identifies a row EXCEPT its quantity."""
    return (a.entity_id, _norm(a.category), _norm(a.subcategory), _norm(a.geo),
            _norm(a.unit), (a.date or ""), _norm(a.description))


def _check_duplicates(acts: list) -> list:
    """Exact duplicates across the WHOLE activity set, not just one upload.

    services/qa.py already flags duplicates inside a single uploaded DataFrame.
    That misses the far more common defect: the same invoice uploaded twice in
    two files, months apart, which double counts.
    """
    out = []
    groups = defaultdict(list)
    for a in acts:
        if a.quantity is None:
            continue
        groups[_row_signature(a) + (round(float(a.quantity), 9),)].append(a)
    for _, rows in groups.items():
        if len(rows) < 2:
            continue
        ids = [r.id for r in rows]
        out.append(_mk("duplicate_row", "high", ids,
                       "one row per (date, category, subcategory, unit, geography, "
                       "description, quantity)",
                       "no exact repeat across the whole activity set",
                       f"{len(rows)} identical rows — the same invoice uploaded twice "
                       f"double counts; qa.py only sees repeats WITHIN one upload"))
    return out


def _check_unit_signature(acts: list, held=frozenset()) -> list:
    """Rows whose quantities differ from a sibling's by a conversion constant.

    The highest-precision check in the set. A generic "this is 40x the others"
    flag is weak evidence; "these two rows are identical except one is exactly
    1000x the other, which is the kWh<->MWh constant" is a near-certain diagnosis
    that names its own remedy and can be re-performed by an assuror by hand. Every
    row of a group is tested, not only its extremes: services/screening_rules.py.
    `held` is the keys of the live findings, kept where another pair would also fit.
    """
    from .screening_rules import check_unit_signature
    return check_unit_signature(acts, held)


def _overlaps(a: ActivityRecord, b: ActivityRecord) -> bool:
    if not (a.coverage_start and a.coverage_end and b.coverage_start and b.coverage_end):
        return False
    return a.coverage_start <= b.coverage_end and b.coverage_start <= a.coverage_end


def _check_coverage_overlap(acts: list) -> list:
    """Two declared consumption windows for the same series that overlap in time.

    An overlapping pair double counts the shared days, and the proration in
    calc.coverage_overlap will apply to both.
    """
    out = []
    groups = defaultdict(list)
    for a in acts:
        if a.coverage_start and a.coverage_end:
            groups[(a.entity_id, _norm(a.category), _norm(a.subcategory),
                    _norm(a.geo), _norm(a.description))].append(a)
    for _, rows in groups.items():
        rows = sorted(rows, key=lambda r: (r.coverage_start or "", r.id))
        for i in range(len(rows) - 1):
            for j in range(i + 1, len(rows)):
                if _overlaps(rows[i], rows[j]):
                    out.append(_mk(
                        "overlapping_coverage_window", "high",
                        [rows[i].id, rows[j].id],
                        "declared consumption windows for the same series do not overlap",
                        "coverage windows are disjoint",
                        f"{rows[i].coverage_start}..{rows[i].coverage_end} overlaps "
                        f"{rows[j].coverage_start}..{rows[j].coverage_end} — the shared "
                        f"days are counted in both rows"))
    return out


def screen(db: Session, organisation_id: int, *,
           materiality_pct: float = DEFAULT_MATERIALITY_PCT,
           trivial_floor_pct: float = DEFAULT_TRIVIAL_FLOOR_PCT,
           now: Optional[str] = None) -> dict:
    """Run every deterministic check over an organisation's activities.

    Findings are persisted by stable key: an existing finding keeps its
    disposition, a resolved defect that reappears re-opens, and a defect that has
    gone away is marked superseded rather than deleted. ISAE 3410 para 69 forbids
    discarding engagement documentation, and a register that silently drops
    cleared items cannot answer "what did you know on the day you signed".

    Every call records a screening pass (services/screening_pass.py): when it ran, the
    thresholds it applied, and a fingerprint of the data it read. A clean screen is
    thereby a fact, and the ledger is read at this materiality until the next screen. The
    data is read once: the rows the checks read are the rows the pass hashes.
    """
    from ..database import lock_organisation
    from .calc import _utcnow_iso
    from . import screening_pass
    from .screening_rules import finding_effect, reopen
    now = now or _utcnow_iso()

    # The organisation's write lock before the read, as an upload and an erasure take it.
    # An activity erased between this read and the findings written on it failed the screen
    # with a 500: a new finding's foreign key, or a re-opened one deleted with its row.
    lock_organisation(db, organisation_id)
    acts = screening_pass.screened_rows(db, organisation_id)
    existing = {f.finding_key: f for f in db.query(ActivityFinding).filter(
        ActivityFinding.organisation_id == organisation_id).all()}
    held = frozenset(k for k, f in existing.items() if f.status != "superseded")

    raw = (_check_row_level(acts) + _check_duplicates(acts)
           + _check_unit_signature(acts, held) + _check_coverage_overlap(acts))

    by_id = {a.id: a for a in acts}
    inventory_kg = 0.0
    for a in acts:
        eff = _effect_kg(db, a)
        if eff is not None:
            inventory_kg += eff
    trivial_floor_kg = _pct_of(inventory_kg, trivial_floor_pct)
    materiality_kg = _pct_of(inventory_kg, materiality_pct)

    seen = set()
    created = reopened = 0

    for f in raw:
        # The effect at risk: the largest of the activities the finding names, or for a
        # duplicate group every copy but the smallest (services/screening_rules.py).
        effect, unquantifiable = finding_effect(
            f["check_code"],
            [_effect_kg(db, by_id[i]) for i in f["activity_ids"] if i in by_id])

        # ISAE 3410 A112: below the clearly-trivial floor a finding need not be
        # accumulated. An UNQUANTIFIABLE effect is never trivial — that is exactly
        # the misstatement an assuror most wants raised.
        trivial = (effect is not None and not unquantifiable
                   and trivial_floor_kg > 0 and effect < trivial_floor_kg
                   and f["severity"] not in ("blocking", "high"))

        key = f["finding_key"]
        seen.add(key)
        row = existing.get(key)
        if row is None:
            if trivial:
                continue
            db.add(ActivityFinding(
                organisation_id=organisation_id,
                activity_id=f["activity_ids"][0],
                related_activity_ids=json.dumps(f["activity_ids"]),
                finding_key=key, check_code=f["check_code"],
                severity=f["severity"], status="open",
                expectation=f["expectation"], threshold=f["threshold"],
                observed=f["observed"],
                estimated_effect_kg=effect,
                effect_quantifiable=not unquantifiable,
                disposition_history="[]",
                screening_version=SCREENING_VERSION,
                detected_at=now, created_at=now))
            created += 1
        else:
            # The defect is still present. Refresh the observation and the effect, keep an
            # acceptance, and RE-OPEN anything superseded or marked corrected: a defect
            # the screen finds again was not corrected. Its disposition goes to history.
            row.observed = f["observed"]
            row.estimated_effect_kg = effect
            row.effect_quantifiable = not unquantifiable
            row.screening_version = SCREENING_VERSION
            if row.status in ("superseded", "corrected"):
                reopen(row, now)
                reopened += 1

    superseded = 0
    for key, row in existing.items():
        if key not in seen and row.status != "superseded":
            # The defect is gone. Never deleted — ISAE 3410 para 69.
            row.status = "superseded"
            superseded += 1

    p = screening_pass.record(db, organisation_id, rows=acts, now=now,
                              materiality_pct=materiality_pct,
                              trivial_floor_pct=trivial_floor_pct)
    db.commit()
    return summary(db, organisation_id,
                   materiality_pct=materiality_pct,
                   trivial_floor_pct=trivial_floor_pct,
                   data_digest=p.activities_fingerprint, judged_against=p) | {
        "screened_at": now,
        "activities_screened": len(acts),
        "findings_created": created,
        "findings_reopened": reopened,
        "findings_superseded": superseded,
    }


_NOW = object()   # summary(): read it from the database as it is now


def summary(db: Session, organisation_id: int, *,
            materiality_pct: Optional[float] = None,
            trivial_floor_pct: Optional[float] = None,
            data_digest=_NOW, judged_against=_NOW) -> dict:
    """The misstatement ledger: what was found, what was cleared, what remains.

    The figure that matters is `accumulated_uncorrected_effect_kg` — ISAE 3410
    para 51(b) has the practitioner revise the plan when accumulated misstatements
    approach materiality, and ISSA 5000 para 160 requires the same evaluation. A
    platform that hands that total over pre-computed has removed real fieldwork.

    Evaluated at the thresholds of the latest screening pass, the preparer's own, unless
    the caller names others; the defaults only where no pass was ever recorded.

    A finding MARKED corrected counts as uncorrected while the data the ledger describes is
    the data that pass read: the pass found every live finding in exactly that data, so no
    correction has reached it (audit UNC-05). `data_digest` is that data's fingerprint
    (screening_pass.digest): the stored activities by default, the run's own at a freeze,
    None where the run's cannot be told, and then the mark is taken as made, as it is once
    the data has changed. `judged_against` is the pass (default: the latest).
    """
    from . import screening_pass
    from .screening_rules import accumulated_effect, materiality_verdict
    last = (screening_pass.latest(db, organisation_id) if judged_against is _NOW
            else judged_against)
    if data_digest is _NOW:
        data_digest = screening_pass.fingerprint(db, organisation_id)[2]
    unmade = (last is not None and data_digest is not None
              and data_digest == last.activities_fingerprint)
    if materiality_pct is None:
        materiality_pct = last.materiality_pct if last else DEFAULT_MATERIALITY_PCT
    if trivial_floor_pct is None:
        trivial_floor_pct = last.trivial_floor_pct if last else DEFAULT_TRIVIAL_FLOOR_PCT
    rows = db.query(ActivityFinding).filter(
        ActivityFinding.organisation_id == organisation_id).order_by(
        ActivityFinding.id).all()
    live = [r for r in rows if r.status != "superseded"]

    by_status, by_severity, by_check = defaultdict(int), defaultdict(int), defaultdict(int)
    for r in live:
        by_status[r.status] += 1
        by_severity[r.severity] += 1
        by_check[r.check_code] += 1

    # UNCORRECTED = open or explicitly accepted, and corrected where the correction has not
    # reached the data. A correction that has no longer contributes: its defect is gone
    # from the figures.
    uncorrected = [r for r in live if r.status in ("open", "accepted")
                   or (unmade and r.status == "corrected")]
    unquantified = [r for r in uncorrected
                    if not r.effect_quantifiable or r.estimated_effect_kg is None]
    # The part of an effect that could be quantified counts, a lower bound: dropped as nil,
    # three copies one of them unpriced added nothing, and the gate said no over them.
    accumulated = accumulated_effect([r for r in uncorrected
                                      if r.estimated_effect_kg is not None])

    inventory_kg = 0.0
    for a in db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == organisation_id, not_voided()).all():
        eff = _effect_kg(db, a)
        if eff is not None:
            inventory_kg += eff
    materiality_kg = _pct_of(inventory_kg, materiality_pct)

    blocking_open = [r for r in live
                     if r.severity == "blocking" and r.status == "open"]

    return {
        "screening_version": SCREENING_VERSION,
        "screening_pass": screening_pass.view(last),
        "findings_total": len(live),
        "by_status": dict(by_status),
        "by_severity": dict(by_severity),
        "by_check": dict(by_check),
        "superseded_retained": len(rows) - len(live),
        "misstatement_ledger": {
            "accumulated_uncorrected_effect_kg": round(accumulated, 6),
            "uncorrected_findings": len(uncorrected),
            "corrected_counted_as_uncorrected": (by_status.get("corrected", 0)
                                                 if unmade else 0),
            "uncorrected_unquantifiable": len(unquantified),
            "materiality_kg": round(materiality_kg, 6),
            "materiality_pct": materiality_pct,
            "trivial_floor_pct": trivial_floor_pct,
            "exceeds_materiality": materiality_verdict(
                materiality_kg > 0 and accumulated > materiality_kg, len(unquantified)),
            "note": "Uncorrected = open OR explicitly accepted, and marked corrected "
                    "while the activity data is still the data the latest screening "
                    "pass found the finding in (corrected_counted_as_uncorrected): the "
                    "correction has not reached the figures. A finding whose "
                    "effect could not be wholly quantified is counted separately and is "
                    "NEVER treated as nil — an unquantified misstatement is exactly "
                    "the kind an assuror most wants raised: the part that could be "
                    "quantified is accumulated, so the total is a lower bound, and "
                    "exceeds_materiality is null (cannot be determined) while such a "
                    "finding remains and that bound does not exceed materiality. Each "
                    "defect is accumulated "
                    "once: a copy in a duplicate group stands for the group's first "
                    "row, so a finding naming a copy names that row's defect again, "
                    "and one naming two copies of a group is the group's own cost "
                    "(every copy but the smallest); then where two findings name the "
                    "same rows, the larger effect counts, not both. "
                    "Materiality and the trivial floor are those of the latest "
                    "screening pass. Mirrors ISAE 3410 "
                    "paras 50-56 / ISSA 5000 paras 153-161.",
        },
        "open_blocking": len(blocking_open),
        "coverage": {
            "categories_with_unit_allowlist": sorted(CATEGORY_UNIT_ALLOWLIST),
            "note": "A category absent from the allow-list is not screened on the "
                    "unit check at all. That is reported here rather than passing "
                    "silently — an unscreened category is not a clean one.",
        },
        "not_screened": {
            "period_over_period_step_change": (
                "IMPLEMENTED SEPARATELY, over DECLARED series only — see "
                "services/series_screen.py and GET /reports/series_screen. The GHG "
                "Protocol Corporate Standard ch.7 rule ('changes of over 10 percent "
                "from year to year may warrant further investigation') needs a stable "
                "series identity, and ActivityRecord carries none by default. The key "
                "is preparer-DECLARED and never written back by the engine: an "
                "inferred one would merge physically distinct sites — the shipped demo "
                "separates HQ from workshop electricity by description string alone — "
                "and report their sum as one trend. A row with no declared key is NOT "
                "screened for period-over-period change, and the unenrolled share is "
                "reported by name rather than passing as clean."),
            "intensity_benchmarks": (
                "NOT IMPLEMENTED. Ratio-to-exposure checks (kWh per m2, litres per "
                "vehicle) need a recorded exposure basis — floor area, fleet size, "
                "headcount — which the model does not carry. Applying a published "
                "benchmark without its area basis, servicing type and climate zone "
                "would compare incomparable things."),
        },
    }


def completeness(db: Session, run, *, as_computed: bool = False) -> dict:
    """Screening blockers and warnings for one run, in the house gate shape.

    A run frozen before screening existed returns the LEGACY branch and is never
    retroactively blocked — the same anti-cliff rule the residual-mix and Scope 3
    temporal gates use. A NULL version means "this predates the requirement", and
    it is never back-filled. A statement frozen at scr-v1 is read exactly as it was,
    so its evidence pack keeps its content hash; from scr-v2 the statement also says
    which screening pass it was judged against and whether the run's data is the data
    that pass screened, and warns when there was none or it is not.

    Each text names the call that clears it; `as_computed` returns them as they were filed,
    which is what the evidence pack's content_hash covers (`remedies.GateTexts`).
    """
    from .remedies import served
    gate = _gate(db, run)
    return gate if as_computed else served(gate)


def _gate(db: Session, run) -> dict:
    from ..models import RunScreeningStatement
    from . import remedies
    from .screening_remedies import Register
    blockers, warnings = remedies.GateTexts(), remedies.GateTexts()
    again, register = remedies.Recompute(db, run, _gate), Register(db, run)
    version = getattr(run, "screening_version", None)
    if version is None:
        warnings.append("this run predates pre-calculation screening: no exception "
                        "register was frozen onto it, so nothing here states whether "
                        "its activity data was screened")
        return {"assessable": True, "legacy": True, "blockers": blockers,
                "warnings": warnings, "statement": None}

    st = db.query(RunScreeningStatement).filter(
        RunScreeningStatement.run_id == run.id).first()
    if st is None:
        blockers.append("the run carries a screening version but no frozen "
                        "screening statement — the freeze did not complete")
        return {"assessable": False, "legacy": False, "blockers": blockers,
                "warnings": warnings, "statement": None}

    if st.open_blocking > 0:
        blockers.refuse(
            "open_blocking",
            f"{st.open_blocking} blocking finding(s) were open when this run was "
            f"computed (non-physical quantity, or a missing unit). Those rows cannot "
            f"produce a defensible figure until corrected or explicitly dispositioned",
            lambda: again("open_blocking", register.fix_rows(
                lambda now: now["open_blocking"],
                lambda f: f.severity == "blocking" and f.status == "open", dispose=True)))
    if st.exceeds_materiality:
        blockers.refuse(
            "exceeds_materiality", **said_apart(
                lambda accumulated, threshold:
                f"accumulated UNCORRECTED misstatement of "
                f"{accumulated} kgCO2e exceeds the "
                f"{st.materiality_pct}% materiality threshold "
                f"({threshold} kgCO2e) — ISAE 3410 para 51(b) has the "
                f"practitioner revise the plan at this point",
                st.accumulated_uncorrected_effect_kg, st.materiality_kg, 1),
            remedy=lambda: again("exceeds_materiality", register.fix_rows(
                lambda now: now["exceeds_materiality"], lambda f: f.estimated_effect_kg)))
    if st.uncorrected_unquantifiable > 0 and st.screening_version == "scr-v1":
        warnings.append(
            f"{st.uncorrected_unquantifiable} uncorrected finding(s) have an effect "
            f"that could not be quantified and are therefore NOT in the accumulated "
            f"total — the true uncorrected effect is at least the stated figure")
    if st.findings_open > 0 and st.open_blocking == 0:
        warnings.append(
            f"{st.findings_open} finding(s) were still open and undispositioned when "
            f"this run was computed")
    extra = {}
    if st.screening_version != "scr-v1":
        from .screening_pass import statement_checks
        more_blockers, more, extra = statement_checks(db, st, run, again, register)
        blockers.take(more_blockers)
        warnings.take(more)

    return {"assessable": True, "legacy": False, "blockers": blockers,
            "warnings": warnings,
            "statement": {
                "screening_version": st.screening_version,
                "screened_at": st.screened_at,
                "findings_total": st.findings_total,
                "findings_open": st.findings_open,
                "findings_corrected": st.findings_corrected,
                "findings_accepted": st.findings_accepted,
                "open_blocking": st.open_blocking,
                "accumulated_uncorrected_effect_kg": st.accumulated_uncorrected_effect_kg,
                "uncorrected_unquantifiable": st.uncorrected_unquantifiable,
                "materiality_kg": st.materiality_kg,
                "materiality_pct": st.materiality_pct,
                "exceeds_materiality": st.exceeds_materiality,
                "frozen_at": st.frozen_at,
            } | extra}


def freeze_onto_run(db: Session, run, organisation_id: int, now: str) -> None:
    """Freeze the screening state onto an immutable run.

    Advisory by design: this NEVER refuses to produce a run. The engine's own
    contract is that every activity lands in a visible bucket and nothing is
    silently dropped, and a gate that produced no run at all would be the first
    mechanism in the platform to leave no evidence artifact behind — the opposite
    trade from "failing soft is only defensible when something is counting". The
    blockers are reported at DISCLOSURE time by completeness(), where a reader can
    see both the figure and the reason to doubt it.

    The ledger is evaluated at the latest screening pass's materiality, and the pass is
    frozen beside a fingerprint of the data the run was computed from
    (screening_pass.run_data: none where that data changed while the run was computed).
    `screened_at` is the pass's time, NULL when none was ever recorded: it was the newest
    finding's detection time, so a clean screen had none.
    """
    from ..models import RunScreeningStatement
    from . import screening_pass
    last = screening_pass.latest(db, organisation_id)
    count, dig = screening_pass.run_data(db, run)
    s = summary(db, organisation_id, data_digest=dig, judged_against=last)
    led = s["misstatement_ledger"]
    db.add(RunScreeningStatement(
        run_id=run.id,
        screening_version=SCREENING_VERSION,
        findings_total=s["findings_total"],
        findings_open=s["by_status"].get("open", 0),
        findings_corrected=s["by_status"].get("corrected", 0),
        findings_accepted=s["by_status"].get("accepted", 0),
        open_blocking=s["open_blocking"],
        accumulated_uncorrected_effect_kg=led["accumulated_uncorrected_effect_kg"],
        uncorrected_unquantifiable=led["uncorrected_unquantifiable"],
        materiality_kg=led["materiality_kg"],
        materiality_pct=led["materiality_pct"],
        trivial_floor_pct=led["trivial_floor_pct"],
        # NOT NULL: None (cannot be determined) is stored False beside the unquantifiable
        # count, and completeness() reads it back (screening_rules.materiality_verdict).
        exceeds_materiality=bool(led["exceeds_materiality"]),
        frozen_at=now,
        **screening_pass.freeze_fields(last, count, dig)))
    run.screening_version = SCREENING_VERSION


def dispose(db: Session, organisation_id: int, finding_id: int, *,
            status: str, reason_code: str, note: str,
            now: Optional[str] = None,
            actor: Optional[str] = None,
            actor_user_id: Optional[int] = None) -> dict:
    """Record a disposition against a finding.

    PCAOB SAPA 11: "Verifying that a review was signed off provides little or no
    evidence by itself about the control's effectiveness." So a bare
    acknowledgement is refused — a disposition must carry a reason code from the
    closed vocabulary AND a substantive note describing what was investigated and
    concluded. A note of "ok" is not audit evidence.

    `actor` is the principal that made the disposition (services/attribution.py). It
    defaults to None and never to a stand-in, as `mapping_audit.record` does: a caller
    that cannot name who decided leaves it NULL, which reads as unattributed.
    """
    from .calc import _utcnow_iso
    now = now or _utcnow_iso()

    if status not in ("corrected", "accepted"):
        return {"disposed": False,
                "reason": "status must be 'corrected' or 'accepted'; a finding is "
                          "never deleted and never silently closed"}
    if reason_code not in DISPOSITION_REASON_CODES:
        return {"disposed": False,
                "reason": f"reason_code must be one of "
                          f"{list(DISPOSITION_REASON_CODES)} — a closed vocabulary "
                          f"keeps accepted findings queryable instead of decaying "
                          f"into free text"}
    if not note or len(note.strip()) < 15:
        return {"disposed": False,
                "reason": "a disposition needs a substantive note describing what was "
                          "investigated and concluded (at least 15 characters). PCAOB "
                          "SAPA 11: a sign-off alone is not evidence of a control"}

    row = db.query(ActivityFinding).filter(
        ActivityFinding.id == finding_id,
        ActivityFinding.organisation_id == organisation_id).first()
    if row is None:
        return {"disposed": False, "reason": "finding not found for this organisation"}
    if row.status == "superseded":
        return {"disposed": False,
                "reason": "this finding is superseded: the defect is no longer present "
                          "in the activity data, so there is nothing to dispose of"}

    row.status = status
    row.disposition_reason_code = reason_code
    row.disposition_note = note.strip()
    row.dispositioned_at = now
    row.disposition_actor = actor
    row.disposition_actor_user_id = actor_user_id
    db.commit()
    return {"disposed": True, "finding_id": row.id, "status": row.status,
            "reason_code": row.disposition_reason_code,
            "dispositioned_at": row.dispositioned_at,
            "dispositioned_by": row.disposition_actor}


def finding_view(row: ActivityFinding) -> dict:
    from .screening_rules import history_view
    return {
        "id": row.id, "finding_key": row.finding_key,
        "check_code": row.check_code, "severity": row.severity, "status": row.status,
        "activity_id": row.activity_id,
        "related_activity_ids": json.loads(row.related_activity_ids or "[]"),
        "expectation": row.expectation,
        "threshold": row.threshold,
        "observed": row.observed,
        "estimated_effect_kg": row.estimated_effect_kg,
        "effect_quantifiable": row.effect_quantifiable,
        "disposition": {
            "reason_code": row.disposition_reason_code,
            "note": row.disposition_note,
            "at": row.dispositioned_at,
            # Always present, so an unattributed disposition (NULL: made before
            # attribution existed) reads differently from a serialiser that forgot.
            "by": row.disposition_actor,
            "by_user_id": row.disposition_actor_user_id,
        },
        # The dispositions a re-opening cleared; None on a finding older than the history.
        "disposition_history": history_view(row),
        "screening_version": row.screening_version,
        "detected_at": row.detected_at,
    }
