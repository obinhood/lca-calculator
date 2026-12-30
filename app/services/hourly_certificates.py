"""Where every certificate the organisation holds went, in one hourly Scope 2 report.

THE HOLE THIS CLOSES
The matcher walks the hours that have load. A certificate produced in an hour with no
load scored (no meter has a row in it, or its load is withheld as ambiguous) was never
drawn, never left over and never rejected: matched, surplus and rejected all read 0 and
it was in no figure at all. A reader adding up the certificates the tenant holds against
the certificates the report accounts for found a hole with no explanation.

NOT MATCHED, NOT SURPLUS: UNKNOWN
Such a certificate gets its own category. Whether it would have matched load is unknown,
because a missing hour is unknown consumption, not zero (hourly_coverage). So it is
counted in no matched figure, in no surplus and in no rejection, and it reduces nothing.
Listed by hour, it is matched or left over like any other once the hour's load is there.

EVERY CERTIFICATE ONCE, AND CHECKED
`reconcile` adds up the figures the report PUBLISHES, read back from the payload by the
path each is published under, against the certificates held, read straight from the
stored rows rather than from the matcher: a check that takes both sides from one place
inherits its defect on both. Any tolerance comes from publication precision, never a
percentage: a percentage wide enough for rounding on a small holding would hide a
missing certificate on a large one. A breakdown that does not add up is not shown.

A REPORT THAT IS NOT AVAILABLE STILL ACCOUNTS FOR THEM
With no load to score, or no hour of the period to read, the report is not available,
and it used to say nothing about certificates at all: 500 kWh held for a period whose
meter data failed to load were in no figure and no list. None can be matched, because
there is no load to match against, so nothing is matched, surplus or rejected and
nothing reduces anything; but every certificate is still listed and checked the same
way (`unavailable`). With a period window, each one placed in it is in an hour with no
scored load, the category above. With none, whether it falls in the period cannot be
determined, so it is counted as such and never as outside the period.
"""
import math
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from ..models import GranularCertificate
from .hourly_finite import fsum
from .hourly_inputs import _certificates_by_hour

# What the two blocks below cover, in the `covers` field the CFE and emissions blocks use.
NO_SCORED_LOAD = "hours_with_no_scored_load"
EVERY_CERTIFICATE = "every_certificate_the_organisation_holds"

# Every kWh figure in the hourly report is published rounded to this many decimals.
PUBLISHED_DP = 6
_HALF_UNIT = 0.5 * 10 ** -PUBLISHED_DP
_LISTED = 50

_NO_DATA = "no meter has load data in this hour"
_AMBIGUOUS = ("this hour's load is withheld as ambiguous (see "
              "hour_coverage.ambiguous_load)")


def _kwh(x: float) -> float:
    return round(x, PUBLISHED_DP) + 0.0          # + 0.0: never publish -0.0


def held(db: Session, organisation_id: int) -> tuple:
    """(count, kWh) of every certificate the organisation holds, from the stored rows."""
    rows = db.query(GranularCertificate.kwh).filter(
        GranularCertificate.organisation_id == organisation_id).all()
    return len(rows), fsum(k or 0.0 for (k,) in rows)


def in_unscored_hours(certs: dict, scored_hours: set, ambiguous: dict) -> dict:
    """The certificate energy placed in hours of the period that have no load scored.

    `certs` is the matcher's {(hour, region): [shares]}; `scored_hours` the hours it
    walked; `ambiguous` the hours whose load is withheld, which are named as such.
    """
    hours = {}
    for (hour, region), items in certs.items():
        if hour in scored_hours:
            continue
        h = hours.setdefault(hour, {"parts": [], "ids": set(), "regions": set()})
        h["parts"].extend(i["kwh"] for i in items)
        h["ids"].update(i["certificate_id"] for i in items)
        h["regions"].add(region)
    ids = set().union(*(h["ids"] for h in hours.values())) if hours else set()
    refs = sorted({f"{i['issuer']}/{i['certificate_ref']}"
                   for (hour, _r), items in certs.items() if hour in hours
                   for i in items})
    order = sorted(hours)
    withheld = sum(1 for h in order if h in ambiguous)
    return {
        "covers": NO_SCORED_LOAD,
        "kwh": _kwh(fsum(p for h in hours.values() for p in h["parts"])),
        "certificates": len(ids),
        "hours": len(order),
        "hours_without_load_data": len(order) - withheld,
        "hours_withheld_as_ambiguous": withheld,
        "hours_listed": [{
            "hour": h, "kwh": _kwh(fsum(hours[h]["parts"])),
            "certificates": len(hours[h]["ids"]),
            "grid_regions": sorted(hours[h]["regions"]),
            "why": _AMBIGUOUS if h in ambiguous else _NO_DATA,
        } for h in order[:_LISTED]],
        "certificate_refs": refs[:_LISTED],
        "would_have_matched": "cannot_determine",
        "note": "Certificate energy produced in hours of the period with no load scored: "
                "no meter has load data in the hour, or its load is withheld as "
                "ambiguous. Whether it would have matched load is unknown, because a "
                "missing hour is unknown consumption, not zero. So it is not counted as "
                "matched, not counted as surplus and not counted as rejected, and it "
                "reduces nothing: not the CFE score, not the emissions. It is listed so "
                "that every certificate held is accounted for once (see "
                "reconciliation). Upload the hour's load, or a 0 kWh row for a meter "
                "that drew nothing, and it is matched or reported as surplus like any "
                "other certificate. `certificates` counts each certificate once even "
                "when only some of its hours are here.",
    }


def _published(payload: dict, path: str) -> float:
    node = payload
    for key in path.split("."):
        node = node[key]
    return node


# (term, the path the figure is published under). Read back from the payload, so the
# breakdown is made of the figures the report states, never a parallel recomputation.
_PUBLISHED_TERMS = (
    ("matched", "cfe.matched_kwh"),
    ("surplus_not_carried_forward", "certificates.surplus_kwh_not_carried_forward"),
    ("rejected_undeliverable", "deliverability.rejected_undeliverable_kwh"),
    ("in_hours_with_no_scored_load", "certificates.in_hours_with_no_scored_load.kwh"),
)


_NOTE = ("Every certificate the organisation holds, accounted for once. The first four "
         "terms are the figures published at `published_as`; the last four are "
         "certificates (or parts of one) never placed in an hour of the period. A "
         "certificate placed in the period may be split across the first four (part "
         "matched, part surplus), so they carry kWh only; certificate_count partitions "
         "the certificates themselves.")
_RELIED_ON = "the matched, surplus and rejected figures above"


def reconcile(payload: dict, held_count: int, held_kwh: float, unplaced: dict,
              published: tuple = _PUBLISHED_TERMS, note: str = _NOTE,
              relied_on: str = _RELIED_ON) -> dict:
    """Certificates held = every category the report puts them in, checked.

    kWh: matched + surplus + rejected + in hours with no scored load + retired for
    another period + unparseable window + outside the period (whole certificates, and
    the part of a certificate whose window straddles the period's edge). Certificates:
    held = retired elsewhere + unparseable + wholly outside + placed in the period. A
    certificate placed in the period can be split across several kWh terms (part
    matched, part surplus), so only the kWh equation can hold within the period.

    `published` names the figures the payload states (an unavailable report states
    only the no-scored-load one). With no period window (`excluded` counts
    `period_cannot_be_scoped`) that term replaces the two outside-the-period terms:
    nothing is known to be outside a period whose hours cannot be read.
    """
    excluded = payload["certificates"]["excluded"]
    terms = [{"term": t, "kwh": _published(payload, p), "published_as": p}
             for t, p in published]
    terms += [
        {"term": "retired_for_another_period",
         "kwh": _kwh(unplaced["retired_for_another_period_kwh"]),
         "certificates": excluded["retired_for_another_period"]},
        {"term": "unparseable_window", "kwh": _kwh(unplaced["unparseable_window_kwh"]),
         "certificates": excluded["unparseable_window"]},
    ]
    if "period_cannot_be_scoped" in excluded:
        where = "period_cannot_be_scoped"
        terms.append({"term": where, "kwh": _kwh(unplaced["period_cannot_be_scoped_kwh"]),
                      "certificates": excluded[where]})
    else:
        where = "outside_period"
        terms += [
            {"term": where, "kwh": _kwh(unplaced["outside_period_kwh"]),
             "certificates": excluded[where]},
            {"term": "outside_period_part_of_certificates_straddling_its_edge",
             "kwh": _kwh(unplaced["straddling_outside_kwh"]),
             "certificates": unplaced["straddling"]},
        ]
    total = _kwh(held_kwh)
    summed = fsum(t["kwh"] for t in terms)
    # A holding or a term too large for a double cannot be checked: its ulp, and so the
    # tolerance, is inf, and |finite - inf| <= inf would pass over the missing figure.
    checkable = math.isfinite(held_kwh) and all(math.isfinite(t["kwh"]) for t in terms)
    difference = total - summed
    # Each published figure is rounded to PUBLISHED_DP decimals, so n rounded terms can
    # sum to at most (n + 1) half-units away from the rounded total. The ulp term is the
    # resolution of a double at the size of the holding: the published figures cannot be
    # finer than it, and the matcher splits each share in a few float operations.
    tolerance = (len(terms) + 1) * (_HALF_UNIT + math.ulp(held_kwh))
    counted = (excluded["retired_for_another_period"] + excluded["unparseable_window"]
               + excluded[where] + unplaced["placed"])
    kwh_ok = checkable and abs(difference) <= tolerance
    count_ok = counted == held_count
    head = {"covers": EVERY_CERTIFICATE, "unit": "kWh",
            "certificates_held": held_count, "certificates_held_kwh": total,
            "read_from": "every certificate row stored for the organisation, counted and "
                         "summed directly, not through the matcher"}
    if not checkable:
        return {**head, "reconciles": False, "terms": None, "unaccounted_kwh": None,
                "unaccounted_certificates": held_count - counted,
                "withheld_reason": "The certificate breakdown is not shown because it "
                                   "cannot be checked: the certificates held, or a figure "
                                   "they are checked against, is too large to represent "
                                   "(see figures_not_finite), and a sum that cannot be "
                                   f"computed cannot be shown to add up. So {relied_on} "
                                   "should not be relied on until it is resolved: report "
                                   "it."}
    if not (kwh_ok and count_ok):
        why = []
        if not kwh_ok:
            why.append(f"the report's certificate figures add up to {_kwh(summed)} kWh "
                       f"against {total} kWh held, {_kwh(difference)} kWh apart, beyond "
                       f"the {tolerance:.3g} kWh that rounding to {PUBLISHED_DP} decimal "
                       f"places can explain")
        if not count_ok:
            why.append(f"{counted} certificates are placed in a category against "
                       f"{held_count} held")
        return {**head, "reconciles": False, "terms": None,
                "unaccounted_kwh": _kwh(difference),
                "unaccounted_certificates": held_count - counted,
                "withheld_reason": "The certificate breakdown is not shown because it does "
                                   "not reproduce the certificates held: " + "; and ".join(
                                       why) + ". A derivation that does not add up would "
                                   "vouch for figures that lose or invent certificate "
                                   f"energy, so {relied_on} should not be relied on until "
                                   "it is resolved: report it."}
    return {
        **head,
        "terms": terms,
        "sum_of_terms_kwh": _kwh(summed),
        "difference_kwh": _kwh(difference),
        "tolerance_kwh": tolerance,
        "tolerance_basis": f"Every kWh figure is published rounded to {PUBLISHED_DP} "
                           f"decimal places, so {len(terms)} rounded terms can differ "
                           f"from the rounded total by at most {len(terms) + 1} half-units "
                           f"of the last place, plus the resolution of a double at the "
                           f"size of the holding. Never a percentage: one wide enough for "
                           f"rounding on a small holding would hide a missing certificate "
                           f"on a large one.",
        "certificate_count": {
            "held": held_count,
            "retired_for_another_period": excluded["retired_for_another_period"],
            "unparseable_window": excluded["unparseable_window"],
            where: excluded[where],
            # With no window nothing is placed, and "0 in the period" would read as a no.
            **({"placed_in_the_period": unplaced["placed"]}
               if where == "outside_period" else {}),
        },
        "reconciles": True,
        "note": note,
    }


# Why a period has no hour to place a certificate in, by the report's refusal.
_UNSCOPED_WHY = {
    "not_found": "the reporting period was not found for this organisation, so there is "
                 "no hour of it to place a certificate in",
    "no_dates": "the reporting period has no usable start/end date, so which hours it "
                "holds, and which certificates fall in them, cannot be determined",
}
_CANNOT_MATCH = (
    "None of these certificates can be matched, because there is no load to match "
    "against: the report is not available (see reason). Nothing is matched, nothing is "
    "surplus and nothing is rejected, and nothing is reduced: no CFE score and no "
    "emissions figure is computed. Every certificate the organisation holds is still "
    "listed, once (see reconciliation). Once there is load to match against, each is "
    "matched, reported as surplus or rejected like any other certificate.")
_NO_TERM = ("Every certificate the organisation holds, accounted for once. There is no "
            "matched, surplus or rejected term: with no load to match against, no "
            "certificate is any of those. ")
_UNAVAILABLE_NOTE = {
    True: _NO_TERM + "The first term is the figure published at `published_as`; the "
                     "other four are certificates (or parts of one) never placed in an "
                     "hour of the period. certificate_count partitions the certificates "
                     "themselves.",
    False: _NO_TERM + "With no hour of the period to place a certificate in, none is "
                      "counted as in the period or outside it: each is retired for "
                      "another period, has an unreadable window, or is counted under "
                      "period_cannot_be_scoped. certificate_count partitions the "
                      "certificates themselves.",
}


def unavailable(db: Session, organisation_id: int, period_id: int,
                start: Optional[datetime] = None, end: Optional[datetime] = None,
                ambiguous: Optional[dict] = None, unscoped: Optional[str] = None) -> dict:
    """The `certificates` block of a report that is not available, checked like #131's.

    With a period window (`start`, `end`), no hour of it has load scored, so each
    certificate placed in it is in `in_hours_with_no_scored_load`, from the same code
    the available report uses; `ambiguous` names the hours whose load is withheld. With
    no window, `unscoped` says why ("not_found" or "no_dates") and the certificates not
    retired elsewhere and with a readable window are `period_cannot_be_scoped`.
    """
    # Imported here: both publish kWh with this module's _kwh.
    from .hourly_apportionment import block as apportioned_block
    from .hourly_retirements import block as retired_for_no_period, for_restated
    certs, excluded, unplaced = _certificates_by_hour(
        db, organisation_id, period_id, start, end)
    block = {"excluded": excluded,
             "retired_for_no_period": retired_for_no_period(
                 db, organisation_id, excluded, unplaced["retired_not_placed"], start, end),
             "retired_for_restated_periods": for_restated(unplaced["from_restated"]),
             # Placed by spreading a multi-hour window, not excluded; nothing is matched here.
             "apportioned": apportioned_block(unplaced["apportioned"])}
    windowed = start is not None
    if windowed:
        block["in_hours_with_no_scored_load"] = in_unscored_hours(
            certs, set(), ambiguous or {})
        published = tuple(t for t in _PUBLISHED_TERMS
                          if t[0] == "in_hours_with_no_scored_load")
    else:
        block["period_cannot_be_scoped"] = {
            "kwh": _kwh(unplaced["period_cannot_be_scoped_kwh"]),
            "certificates": excluded["period_cannot_be_scoped"],
            "certificate_refs": unplaced["period_cannot_be_scoped_refs"][:_LISTED],
            "why": _UNSCOPED_WHY[unscoped],
            "note": "Certificates not retired for another period and with a readable "
                    "production window. There is no hour of the period to place them "
                    "in (see why), so none is counted as in the period and none as "
                    "outside it: which it is cannot be determined.",
        }
        published = ()
    block["cannot_match"] = _CANNOT_MATCH
    # Read back from the block as it is published, against the stored rows.
    block["reconciliation"] = reconcile(
        {"certificates": block}, *held(db, organisation_id), unplaced,
        published=published, note=_UNAVAILABLE_NOTE[windowed],
        relied_on="the certificate figures in this block")
    return block
