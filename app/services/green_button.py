"""Green Button "Download My Data" interval import for hourly Scope 2.

Green Button is the NAESB REQ.21 Energy Services Provider Interface (ESPI) Atom feed
that US and Canadian utilities let a customer download from their own account. It is a
FILE the customer already holds, so importing it involves no third-party credential.
"Connect My Data" — the automated feed — needs an OAuth registration with each utility
and is not built.

EVERY RULE BELOW IS A WAY TO GET A WRONG NUMBER
* Units. Only `uom` 72 (Wh) is energy here; `powerOfTenMultiplier` scales it (-3 is
  mWh, 3 is kWh). Demand in W, reactive VArh, gas therms: refused, never read as kWh.
  A ReadingType with no multiplier is refused — the guess is a factor of 1,000.
* Accumulation. Only deltaData (4) — the energy WITHIN each interval — is summed.
  Cumulative register reads summed as deltas would count the same energy at every read.
* Direction. Only forward (1) delivered energy is consumption. Reverse (19) is export
  and is NEVER netted against it; net (4) already has exports subtracted. Both
  understate Scope 2, so neither is imported, and a file with only reverse data
  imports nothing and says so.
* Hours. Timestamps are UTC epoch seconds. Sub-hourly intervals are summed into an hour
  ONLY when they cover it exactly once. A partly covered hour is rejected, not stored
  short — an understated hour makes matching look better than it is. An interval
  longer than an hour, or straddling a boundary, cannot be split without inventing a
  load shape: refused. Overlapping or duplicate intervals: the hour is refused rather
  than double counted.
* Quality. Estimated readings (8, 9) are imported — the utility bills on them — but the
  estimated kWh is stored beside the hour and the matching report states its share.
  Projected (12) and weather-normalised (15) values are not energy that was delivered:
  refused.
* Hostile XML. Any DTD is refused at its first byte (see `parse_xml`).

A rejected hour is ABSENT and reported. It is never stored as zero.
"""
import re
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urlparse
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat

from .hourly_scope2 import _hour_key

ATOM = "{http://www.w3.org/2005/Atom}"
ESPI = "{http://naesb.org/espi}"
SOURCE_FORMAT = "green_button_espi"
# A year of 15-minute data with costs and quality flags is ~9 MB; the cap leaves room
# for two meters. Larger exports can be downloaded by date range and sent in parts.
MAX_BYTES = 20 * 1024 * 1024
HOUR = 3600
_EPOCH = datetime(1970, 1, 1)
_LATEST = int((datetime(2100, 1, 1) - _EPOCH).total_seconds())

UOM_WH = 72
_UOM_NAMES = {0: "none", 38: "W — demand, a rate, not energy", 61: "VA", 63: "VAr",
              71: "VAh — apparent energy", 73: "VArh — reactive energy", 42: "m3",
              119: "ft3", 169: "therm"}
FLOW_FORWARD, FLOW_NET, FLOW_REVERSE = 1, 4, 19
ACCUMULATION_DELTA = 4
_CUMULATIVE = {1: "bulkQuantity", 3: "cumulative", 9: "summation"}
_PLAIN_QUALIFIERS = {0, 12, 26}                      # none, normal, sum
_MULTIPLIERS = {-12, -9, -6, -3, -2, -1, 0, 1, 2, 3, 6, 9, 12}
SERVICE_ELECTRICITY = 0
_ELECTRIC_COMMODITIES = {1, 2}                       # secondary / primary metered

QUALITY_NAMES = {0: "valid", 7: "manually_edited", 8: "estimated_reference_day",
                 9: "estimated_linear_interpolation", 10: "questionable", 11: "derived",
                 12: "projected", 13: "mixed", 14: "raw", 15: "normalized_for_weather",
                 16: "other", 17: "validated", 18: "verified", 19: "revenue_quality"}
ESTIMATED_QUALITIES = frozenset({8, 9})
REFUSED_QUALITIES = {
    12: "projected (12): a forecast, not energy that was delivered",
    15: "normalized for weather (15): an adjusted figure, not energy that was delivered",
}


class GreenButtonError(ValueError):
    """The file as a whole cannot be read or attributed. Nothing from it is stored."""


class _Refused(Exception):
    pass


def parse_xml(raw: bytes):
    """Element tree from untrusted bytes, refusing any DTD or entity declaration.

    ESPI is defined by an XML Schema, so a Green Button file has no reason to carry a
    DTD — and a DTD is how entity expansion ("billion laughs") and external entities
    (XXE) arrive. It is refused when expat reaches `<!DOCTYPE`, BEFORE the internal
    subset is read, so no entity is ever declared. That is defusedxml's strictest mode
    (forbid_dtd) on the stdlib parser, with no new dependency.
    """
    parser = expat.ParserCreate(namespace_separator="}")
    builder = TreeBuilder()

    def refuse(what):
        def handler(*_args):
            raise _Refused(what)
        return handler

    parser.StartDoctypeDeclHandler = refuse("a DTD (<!DOCTYPE>)")
    parser.EntityDeclHandler = refuse("an entity declaration")
    parser.UnparsedEntityDeclHandler = refuse("an unparsed entity declaration")
    parser.ExternalEntityRefHandler = refuse("an external entity reference")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def qname(name):
        return "{" + name if "}" in name else name

    parser.StartElementHandler = lambda name, attrs: builder.start(
        qname(name), {qname(k): v for k, v in attrs.items()})
    parser.EndElementHandler = lambda name: builder.end(qname(name))
    parser.CharacterDataHandler = builder.data
    parser.buffer_text = True
    try:
        parser.Parse(raw, True)
    except _Refused as exc:
        raise GreenButtonError(
            f"the file declares {exc}. A Green Button file needs none, and a DTD is how "
            f"entity-expansion and external-entity attacks are delivered, so the file is "
            f"refused unread.")
    except expat.ExpatError as exc:
        raise GreenButtonError(f"the file is not well-formed XML: {exc}")
    return builder.close()


def _int(el) -> Optional[int]:
    # Bounded: no ESPI integer needs 19 digits, and int() of a 5,000-digit string raises.
    text = (el.text or "").strip() if el is not None else ""
    return int(text) if re.fullmatch(r"-?[0-9]{1,18}", text) else None


def _decimal(el) -> Optional[Decimal]:
    if el is None or el.text is None:
        return None
    try:
        d = Decimal(el.text.strip())
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _norm(href: Optional[str]) -> str:
    """A link's path, so an absolute and a host-relative href to one resource agree."""
    return urlparse((href or "").strip()).path.rstrip("/")


class _Entry:
    def __init__(self, el):
        self.self_href, self.up_href, self.related = "", "", set()
        for link in el.findall(ATOM + "link"):
            rel, href = link.get("rel"), _norm(link.get("href"))
            if rel == "self":
                self.self_href = href
            elif rel == "up":
                self.up_href = href
            elif rel == "related" and href:
                self.related.add(href)
        self.title = (el.findtext(ATOM + "title") or "").strip() or None
        content = el.find(ATOM + "content")
        self.resources = ([c for c in content if c.tag.startswith(ESPI)]
                          if content is not None else [])


def _parents(child: _Entry, parents: dict, collection: str) -> list:
    """Self hrefs of every parent entry this child entry hangs off.

    ESPI ties resources together by URL: an IntervalBlock's `up` link is its
    MeterReading's `.../IntervalBlock` collection, which that MeterReading also lists as
    `related`. Ambiguity (two parents) is returned as such, never resolved by guessing.
    """
    hits = []
    for p_self, parent in parents.items():
        coll = f"{p_self}/{collection}"
        if (child.up_href == coll or child.self_href.startswith(coll + "/")
                or (child.up_href and child.up_href in parent.related)):
            hits.append(p_self)
    return hits


def _interpret(rt, service_kind: Optional[int]) -> tuple:
    """(status, reason, powerOfTenMultiplier) for one ReadingType.

    status: 'imported' | 'not_consumption' (reverse flow) | 'refused'. Absence of a
    field that decides the number is a refusal — unknown is never read as a default.
    """
    def field(name):
        return _int(rt.find(ESPI + name))

    flow = field("flowDirection")
    if flow == FLOW_REVERSE:
        return ("not_consumption", "reverse flow (19): energy exported to the grid. It is "
                "not consumption and is never netted against it — that understates Scope 2.",
                None)
    if flow == FLOW_NET:
        return ("refused",
                "net flow (4): delivered minus received. Exports are already subtracted, "
                "which understates consumption; only forward (1) energy is imported.", None)
    if flow != FLOW_FORWARD:
        return ("refused", f"flowDirection {flow if flow is not None else 'absent'}: only "
                "forward (1) delivered energy is consumption", None)
    uom = field("uom")
    if uom != UOM_WH:
        return ("refused", f"uom {uom if uom is not None else 'absent'} "
                f"({_UOM_NAMES.get(uom, 'not Wh')}) is not real energy in Wh (72), and is "
                "not read as energy", None)
    acc = field("accumulationBehaviour")
    if acc in _CUMULATIVE:
        return ("refused", f"accumulationBehaviour {acc} ({_CUMULATIVE[acc]}): register "
                "reads, not per-interval energy. Summed as deltas they would count the "
                "same energy at every read; differencing them needs read instants and "
                "rollover rules the file does not pin down.", None)
    if acc != ACCUMULATION_DELTA:
        return ("refused", f"accumulationBehaviour {acc if acc is not None else 'absent'}: "
                "only deltaData (4), the energy within each interval, is read", None)
    qualifier = field("dataQualifier")
    if qualifier is not None and qualifier not in _PLAIN_QUALIFIERS:
        return ("refused", f"dataQualifier {qualifier}: the values are a statistic of the "
                "energy (average, maximum, ...), not the energy itself", None)
    mult = field("powerOfTenMultiplier")
    if mult not in _MULTIPLIERS:
        return ("refused", f"powerOfTenMultiplier {mult if mult is not None else 'absent'}"
                ": the scale of every value is unknown, so none is read", None)
    commodity = field("commodity")
    signals = []
    if service_kind is not None:
        signals.append(service_kind == SERVICE_ELECTRICITY)
    if commodity not in (None, 0):
        signals.append(commodity in _ELECTRIC_COMMODITIES)
    if not signals:
        return ("refused", "neither the UsagePoint's ServiceCategory nor the "
                "ReadingType's commodity identifies this as electricity", None)
    if not all(signals):
        return ("refused", f"not electricity (ServiceCategory kind {service_kind}, "
                f"commodity {commodity}); hourly Scope 2 is purchased electricity", None)
    return "imported", None, mult


def _merge(spans: list) -> tuple:
    """Refused spans of one reading, merged into disjoint runs sorted by start."""
    runs = []
    for start, end, reason in sorted(spans):
        if runs and start < runs[-1][1]:
            runs[-1][1] = max(runs[-1][1], end)
            runs[-1][2].add(reason)
        else:
            runs.append([start, end, {reason}])
    return [r[0] for r in runs], runs


def _refusals_in(merged, hour: int) -> set:
    """Reasons of refused intervals overlapping [hour, hour + 1h) — by bisection, so a
    long refused interval costs nothing to check and is never expanded hour by hour."""
    if not merged:
        return set()
    starts, runs = merged
    i = bisect_left(starts, hour + HOUR) - 1
    return runs[i][2] if i >= 0 and runs[i][1] > hour else set()


def _iso(epoch: int) -> str:
    return (_EPOCH + timedelta(seconds=epoch)).strftime("%Y-%m-%dT%H:%M:%S")


def parse_green_button(raw: bytes, metering_point: Optional[str] = None) -> dict:
    """Hour rows plus every reason anything in the file was not turned into one.

    Pure: touches no database. `rows` carry exact sums (Decimal) converted to float.
    """
    root = parse_xml(raw)
    if root.tag != ATOM + "feed":
        raise GreenButtonError("the document is not an Atom <feed>, which is what a "
                               "Green Button Download My Data file is")
    ups, up_res, mrs, rts, blocks = {}, {}, {}, {}, []
    for el in root.findall(ATOM + "entry"):
        entry = _Entry(el)
        for res in entry.resources:
            kind = res.tag[len(ESPI):]
            if kind == "IntervalBlock":
                blocks.append((entry, res))
            elif entry.self_href and kind == "UsagePoint":
                ups[entry.self_href], up_res[entry.self_href] = entry, res
            elif entry.self_href and kind == "MeterReading":
                mrs[entry.self_href] = entry
            elif entry.self_href and kind == "ReadingType":
                rts[entry.self_href] = res

    readings = {}
    for mr_self, mr in sorted(mrs.items()):
        rt_hits = sorted(h for h in mr.related if h in rts)
        up_hits = _parents(mr, ups, "MeterReading")
        up_self = up_hits[0] if len(up_hits) == 1 else None
        info = {"meter_reading": mr_self, "title": mr.title, "usage_point": up_self,
                "reading_type": rt_hits[0] if len(rt_hits) == 1 else None,
                "metering_point": None, "intervals": 0}
        readings[mr_self] = info
        if len(rt_hits) != 1:
            info.update(status="refused", reason=f"linked to {len(rt_hits)} ReadingTypes; "
                        "without exactly one, the unit and direction are unknown")
            continue
        kind = (_int(up_res[up_self].find(f"{ESPI}ServiceCategory/{ESPI}kind"))
                if up_self else None)
        status, reason, mult = _interpret(rts[rt_hits[0]], kind)
        info.update(status=status, reason=reason, power_of_ten_multiplier=mult)
        if status != "imported":
            continue
        info["metering_point"] = metering_point or (
            up_self.rsplit("/", 1)[-1] if up_self else None)
        if not info["metering_point"]:
            info.update(status="refused", reason=f"tied to {len(up_hits)} UsagePoints, so "
                        "the meter is unknown; pass metering_point to name it")

    meters = defaultdict(set)
    for info in readings.values():
        if info["status"] == "imported":
            meters[info["metering_point"]].add(info["usage_point"] or info["meter_reading"])
    for point, sources in meters.items():
        if len(sources) > 1:
            raise GreenButtonError(
                f"{len(sources)} usage points would be stored as metering point "
                f"'{point}': they would be summed into one meter or overwrite each other. "
                + ("Upload without metering_point, or one usage point per file."
                   if metering_point else "Split the file per usage point and name each "
                   "with metering_point."))

    buckets = defaultdict(list)       # (point, hour) -> [(start, end, kwh, estimated, mr)]
    refused_spans = defaultdict(list)  # meter reading -> [(start, end, reason)]
    refused, quality = [], defaultdict(int)
    unlinked_blocks, intervals_read = 0, 0

    for entry, block in blocks:
        hits = _parents(entry, mrs, "IntervalBlock")
        if len(hits) != 1:
            unlinked_blocks += 1
            continue
        info = readings[hits[0]]
        for ir in block.findall(ESPI + "IntervalReading"):
            info["intervals"] += 1
            if info["status"] != "imported":
                continue
            intervals_read += 1
            tp = ir.find(ESPI + "timePeriod")
            start = _int(tp.find(ESPI + "start")) if tp is not None else None
            duration = _int(tp.find(ESPI + "duration")) if tp is not None else None
            value = _decimal(ir.find(ESPI + "value"))
            flags = ir.findall(f"{ESPI}ReadingQuality/{ESPI}quality")
            codes = {_int(q) for q in flags}
            if not flags:
                quality["not_reported"] += 1
            for c in codes:
                quality[QUALITY_NAMES.get(c, "unrecognised")] += 1
            placeable = start is not None and 0 <= start <= _LATEST
            reason = None
            if start is None or duration is None:
                reason = "timePeriod start or duration missing or not an integer"
            elif duration <= 0:
                reason = f"non-positive duration {duration}"
            elif not placeable or start + duration > _LATEST:
                reason = "start is not a UTC epoch-seconds instant between 1970 and 2100"
            elif duration > HOUR:
                reason = (f"interval of {duration} s is longer than an hour; splitting it "
                          "across hours would assume a load shape nobody measured")
            elif start % HOUR + duration > HOUR:
                reason = ("interval straddles an hour boundary; splitting it would "
                          "assume a load shape nobody measured")
            elif value is None:
                reason = "value missing or not a number"
            elif value < 0:
                reason = "negative value for forward delta energy"
            elif any(c is None or c not in QUALITY_NAMES for c in codes):
                reason = "ReadingQuality is not a defined QualityOfReading code"
            elif codes & REFUSED_QUALITIES.keys():
                reason = REFUSED_QUALITIES[min(codes & REFUSED_QUALITIES.keys())]
            if reason:
                refused.append({"meter_reading": info["meter_reading"],
                                "metering_point": info["metering_point"],
                                "start": _iso(start) if placeable else start,
                                "duration_s": duration, "reason": reason})
                if placeable:
                    # The refused interval still marks the hours it claims: the same
                    # reading saying two things about one hour is not resolved by
                    # keeping whichever version happened to parse.
                    end = start + duration if duration and duration > 0 else start + 1
                    refused_spans[info["meter_reading"]].append((start, end, reason))
                continue
            kwh = value.scaleb(info["power_of_ten_multiplier"] - 3)
            buckets[(info["metering_point"], start - start % HOUR)].append(
                (start, start + duration, kwh, bool(codes & ESTIMATED_QUALITIES),
                 info["meter_reading"]))

    merged = {mr: _merge(spans) for mr, spans in refused_spans.items()}

    rows, rejected = [], []
    for (point, hour), ivs in sorted(buckets.items()):
        ivs.sort()
        why = sorted(set().union(*(_refusals_in(merged.get(mr), hour)
                                   for mr in {iv[4] for iv in ivs})))
        covered = sum(end - start for start, end, *_ in ivs)
        overlap = any(b[0] < a[1] for a, b in zip(ivs, ivs[1:]))
        if why:
            reason = "the hour includes an interval refused from the same reading: " \
                     + "; ".join(why)
        elif overlap:
            reason = ("overlapping or duplicate intervals: summing them would double "
                      "count, and choosing one would be a guess")
        elif covered != HOUR:
            reason = (f"partial hour: intervals cover {covered} of {HOUR} seconds. An "
                      "hour is stored only when fully covered; a short hour would make "
                      "matching look better than it is")
        else:
            rows.append({"metering_point": point, "hour_start": _hour_key(
                _EPOCH + timedelta(seconds=hour)),
                "kwh": float(sum(iv[2] for iv in ivs)),
                "estimated_kwh": float(sum((iv[2] for iv in ivs if iv[3]), Decimal(0))),
                "intervals": len(ivs)})
            continue
        rejected.append({"metering_point": point, "hour_start": _iso(hour),
                         "intervals": len(ivs), "seconds_covered": covered,
                         "reason": reason})

    return {"rows": rows, "rejected_hours": rejected, "refused_intervals": refused,
            "readings": list(readings.values()), "unlinked_interval_blocks": unlinked_blocks,
            "intervals_read": intervals_read, "quality": dict(sorted(quality.items()))}


def nothing_imported_reason(parsed: dict) -> str:
    """Why a file produced no storable hour — always something specific, never silence."""
    statuses = [r["status"] for r in parsed["readings"]]
    if not statuses:
        return "the file contains no MeterReading, so there is no interval data to import"
    if "imported" not in statuses:
        if all(s == "not_consumption" for s in statuses):
            return ("the file carries only reverse-flow (19) readings — energy exported to "
                    "the grid. Export is not consumption and is never netted against it, "
                    "so there is nothing to import as Scope 2 load.")
        return ("no reading in the file is forward electricity energy that can be "
                "interpreted: " + "; ".join(sorted({r["reason"] for r in parsed["readings"]
                                                    if r["reason"]})))
    return ("no hour was covered completely and unambiguously by forward energy "
            "intervals; see rejections and refused_intervals")


def import_green_button(db, organisation_id: int, raw: bytes, *, filename: Optional[str],
                        grid_region: str, metering_point: Optional[str] = None) -> dict:
    """Parse, then store every complete hour through the ONE shared load-row rule.

    Does not commit: the caller commits only when something was accepted, so a file
    that imports nothing leaves nothing behind.
    """
    from .hourly_load_store import differently_spelled_hours, store_load_row
    parsed = parse_green_button(raw, metering_point)
    rejected = list(parsed["rejected_hours"])
    stored, spellings = [], {}
    for row in parsed["rows"]:
        point = row["metering_point"]
        if point not in spellings:
            spellings[point] = differently_spelled_hours(db, organisation_id, point)
        clash = spellings[point].get(row["hour_start"])
        rejection = {"reason": f"this hour is already stored for this metering point as "
                               f"{sorted(clash)}; storing it again under another spelling "
                               f"would double count it"} if clash else store_load_row(
            db, organisation_id, hour_start=row["hour_start"], kwh=row["kwh"],
            grid_region=grid_region, metering_point=point, source_file=filename,
            source_format=SOURCE_FORMAT, estimated_kwh=row["estimated_kwh"])
        if rejection is None:
            stored.append(row)
        else:
            rejected.append({"metering_point": point, "hour_start": row["hour_start"],
                             "intervals": row["intervals"], **rejection})

    rejected.sort(key=lambda r: (r["metering_point"] or "", r["hour_start"]))
    hours = sorted(r["hour_start"] for r in stored)
    return {
        "format": SOURCE_FORMAT,
        "accepted": len(stored),
        "rejected": len(rejected),
        "rejections": rejected[:50],
        "grid_region": grid_region,
        "metering_points": sorted({r["metering_point"] for r in stored}),
        "first_hour": hours[0] if hours else None,
        "last_hour": hours[-1] if hours else None,
        "kwh_imported": float(sum(Decimal(repr(r["kwh"])) for r in stored)),
        "estimated_kwh_imported": float(sum(Decimal(repr(r["estimated_kwh"]))
                                            for r in stored)),
        "readings": parsed["readings"],
        "intervals_read": parsed["intervals_read"],
        "intervals_refused": len(parsed["refused_intervals"]),
        "refused_intervals": parsed["refused_intervals"][:50],
        "unlinked_interval_blocks": parsed["unlinked_interval_blocks"],
        "quality": parsed["quality"],
        "nothing_imported_reason": None if stored else (
            nothing_imported_reason(parsed) if not parsed["rows"] else
            "every complete hour in the file was refused at storage; see rejections"),
        "note": "Only forward (delivered) electricity is imported; export is never netted "
                "against it. A rejected hour is NOT stored as zero load: it is absent, and "
                "the matching report counts the gap and the estimated share.",
    }
