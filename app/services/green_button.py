"""Green Button "Download My Data" interval parsing for hourly Scope 2.

Green Button is the NAESB REQ.21 Energy Services Provider Interface (ESPI) Atom feed
that US and Canadian utilities let a customer download from their own account. It is a
FILE the customer already holds, so importing it involves no third-party credential.
"Connect My Data" — the automated feed — needs an OAuth registration with each utility
and is not built. This module is pure; green_button_import.py stores what it yields.

EVERY RULE BELOW IS A WAY TO GET A WRONG NUMBER
* Units. Only `uom` 72 (Wh) of kind energy is read; `powerOfTenMultiplier` scales it.
  Demand, reactive energy, gas units: refused. No multiplier: refused, not guessed.
* Accumulation. Only deltaData (4) is summed; cumulative register reads are refused.
* Direction. Only forward (1) is consumption. Reverse (19) is never netted against it;
  net (4) is refused. A file with only reverse data imports nothing and says so.
* Subsets. A TOU bucket, consumption tier or critical-peak period is part of a meter's
  energy, not all of it; read as the whole meter its off-bucket zeros become hours that
  score as perfectly matched. Refused.
* Hours. UTC epoch seconds. Intervals are summed into an hour ONLY when they cover it
  exactly once; partial hours are rejected, not stored short; intervals longer than an
  hour or straddling one are refused, not split; overlaps refuse the hour.
* Quality. Estimated (8, 9) is imported and its kWh carried; projected (12) and weather-
  normalised (15) are refused. ReadingType.defaultQuality applies to every reading
  that carries no ReadingQuality of its own.
* Ambiguity. A resource defined twice, or a field given twice, is refused — never
  resolved by whichever copy happened to be read first or last.
* Hostile XML. Any DTD is refused at its first byte; size and shape are capped
  (safe_xml.py).

A rejected hour is ABSENT and reported. It is never stored as zero.
"""
import json
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional
from urllib.parse import urlparse

from .hourly_time import _hour_key
from .safe_xml import XMLRefused, parse as _parse_xml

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
_ENERGY_KINDS = {0, 12}                              # none, energy
_MULTIPLIERS = {-12, -9, -6, -3, -2, -1, 0, 1, 2, 3, 6, 9, 12}
_SUBSET_FIELDS = ("tou", "cpp", "consumptionTier")   # 0 or absent = not a subset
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


def _int(el) -> Optional[int]:
    # Bounded: no ESPI integer needs 19 digits, and int() of a 5,000-digit string raises.
    text = (el.text or "").strip() if el is not None else ""
    return int(text) if re.fullmatch(r"-?[0-9]{1,18}", text) else None


def _decimal(el) -> Optional[Decimal]:
    """ESPI values are integers (Int48). A plain bounded decimal is accepted; an exponent
    is not — `1E999999999` is finite to Decimal and overflows the first arithmetic."""
    text = (el.text or "").strip() if el is not None else ""
    return Decimal(text) if re.fullmatch(r"-?[0-9]{1,18}(\.[0-9]{1,18})?", text) else None


def _norm(href: Optional[str]) -> str:
    """A link's path, so an absolute and a host-relative href to one resource agree."""
    return urlparse((href or "").strip()).path.rstrip("/")


def source_identity(href: str, atom_id: Optional[str]) -> tuple:
    """(host, path, atom id) for a UsagePoint, normalised so one meter has one identity.

    The host is kept because `UsagePoint/1` alone names a different meter at every
    utility that numbers from 1. It is lower-cased and a default port dropped, and the
    scheme is ignored: `Utility.Example`, `utility.example:443` and `http://utility.example`
    are one data custodian, and reading them as three stored one meter three times. A
    urn:uuid atom id is lower-cased (RFC 4122 hex is case-insensitive). "" = absent.
    """
    url = urlparse(href.strip())
    try:
        port = url.port
    except ValueError:
        port = None
    host = (url.hostname or "") + (f":{port}" if port and port not in (80, 443) else "")
    atom = (atom_id or "").strip()
    if re.fullmatch(r"urn:uuid:[0-9a-f-]+", atom, re.I):
        atom = atom.lower()
    return host, url.path.rstrip("/"), atom


def derived_name(source: tuple) -> str:
    """The metering point a source is stored under when the caller does not name one."""
    host, path, _ = source
    return (host + path).lstrip("/")


def has_identity(source: tuple) -> bool:
    """A host-relative href with no atom id names nothing that survives the file: two
    utilities' `/UsagePoint/1` would be the same meter to us."""
    host, _, atom = source
    return bool(host or atom)


def _repeated(el) -> list:
    """ESPI child elements that occur more than once under `el` (ReadingQuality may)."""
    return sorted(t[len(ESPI):] for t, n in Counter(c.tag for c in el).items()
                  if n > 1 and t.startswith(ESPI) and t != ESPI + "ReadingQuality")


class _Entry:
    def __init__(self, el):
        self.self_href, self.self_raw, self.up_href, self.related = "", "", "", set()
        for link in el.findall(ATOM + "link"):
            rel, href = link.get("rel"), _norm(link.get("href"))
            if rel == "self":
                self.self_href, self.self_raw = href, link.get("href") or ""
            elif rel == "up":
                self.up_href = href
            elif rel == "related" and href:
                self.related.add(href)
        self.atom_id = (el.findtext(ATOM + "id") or "").strip() or None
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


def _service_kind(up) -> tuple:
    """(ServiceCategory kind or None, refusal reason or None) for a UsagePoint."""
    if up is None:
        return None, None
    category = up.findall(ESPI + "ServiceCategory")
    if _repeated(up) or len(category) == 1 and _repeated(category[0]):
        return None, "the UsagePoint repeats a field, so which service it is is unknown"
    return (_int(category[0].find(ESPI + "kind")) if category else None), None


def _interpret(rt, service_kind: Optional[int]) -> tuple:
    """(status, reason, powerOfTenMultiplier, defaultQuality) for one ReadingType.

    status: 'imported' | 'not_consumption' (reverse flow) | 'refused'. Absence of a
    field that decides the number is a refusal — unknown is never read as a default.
    defaultQuality is returned as (present, code): present-but-unreadable is not absent.
    """
    def field(name):
        return _int(rt.find(ESPI + name))

    if _repeated(rt):
        return ("refused", f"the ReadingType gives {', '.join(_repeated(rt))} more than "
                "once; which copy describes the values is unknowable", None, None)
    flow = field("flowDirection")
    if flow == FLOW_REVERSE:
        return ("not_consumption", "reverse flow (19): energy exported to the grid. It is "
                "not consumption and is never netted against it — that understates Scope 2.",
                None, None)
    if flow == FLOW_NET:
        return ("refused",
                "net flow (4): delivered minus received. Exports are already subtracted, "
                "which understates consumption; only forward (1) energy is imported.",
                None, None)
    if flow != FLOW_FORWARD:
        return ("refused", f"flowDirection {flow if flow is not None else 'absent'}: only "
                "forward (1) delivered energy is consumption", None, None)
    uom, kind = field("uom"), rt.find(ESPI + "kind")
    if uom != UOM_WH:
        return ("refused", f"uom {uom if uom is not None else 'absent'} "
                f"({_UOM_NAMES.get(uom, 'not Wh')}) is not real energy in Wh (72), and is "
                "not read as energy", None, None)
    if kind is not None and _int(kind) not in _ENERGY_KINDS:
        return ("refused", f"ReadingType kind {(kind.text or '').strip()} is not energy "
                "(12); a demand or power reading in Wh is not consumption", None, None)
    acc = field("accumulationBehaviour")
    if acc in _CUMULATIVE:
        return ("refused", f"accumulationBehaviour {acc} ({_CUMULATIVE[acc]}): register "
                "reads, not per-interval energy. Summed as deltas they would count the "
                "same energy at every read; differencing them needs read instants and "
                "rollover rules the file does not pin down.", None, None)
    if acc != ACCUMULATION_DELTA:
        return ("refused", f"accumulationBehaviour {acc if acc is not None else 'absent'}: "
                "only deltaData (4), the energy within each interval, is read", None, None)
    qualifier = field("dataQualifier")
    if qualifier is not None and qualifier not in _PLAIN_QUALIFIERS:
        return ("refused", f"dataQualifier {qualifier}: the values are a statistic of the "
                "energy (average, maximum, ...), not the energy itself", None, None)
    subset = [f for f in _SUBSET_FIELDS
              if rt.find(ESPI + f) is not None and field(f) != 0]
    if subset:
        return ("refused", f"the ReadingType is one {'/'.join(subset)} bucket of the "
                "meter's energy, not all of it; read as the whole meter its off-bucket "
                "zeros would score as perfectly matched", None, None)
    mult = field("powerOfTenMultiplier")
    if mult not in _MULTIPLIERS:
        return ("refused", f"powerOfTenMultiplier {mult if mult is not None else 'absent'}"
                ": the scale of every value is unknown, so none is read", None, None)
    commodity = field("commodity")
    signals = []
    if service_kind is not None:
        signals.append(service_kind == SERVICE_ELECTRICITY)
    if commodity not in (None, 0):
        signals.append(commodity in _ELECTRIC_COMMODITIES)
    if not signals:
        return ("refused", "neither the UsagePoint's ServiceCategory nor the "
                "ReadingType's commodity identifies this as electricity", None, None)
    if not all(signals):
        return ("refused", f"not electricity (ServiceCategory kind {service_kind}, "
                f"commodity {commodity}); hourly Scope 2 is purchased electricity",
                None, None)
    default = rt.find(ESPI + "defaultQuality")
    return "imported", None, mult, (default is not None, _int(default))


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


def _interval_refusal(ir, start, duration, value, codes) -> Optional[str]:
    """Why one IntervalReading cannot be read, or None. Order decides the reported reason."""
    tp = ir.find(ESPI + "timePeriod")
    if _repeated(ir) or (tp is not None and _repeated(tp)):
        return ("the IntervalReading gives "
                + ", ".join(_repeated(ir) + (_repeated(tp) if tp is not None else []))
                + " more than once; which copy is the reading is unknowable")
    if start is None or duration is None:
        return "timePeriod start or duration missing or not an integer"
    if duration <= 0:
        return f"non-positive duration {duration}"
    if not 0 <= start <= _LATEST or start + duration > _LATEST:
        return "start is not a UTC epoch-seconds instant between 1970 and 2100"
    if duration > HOUR:
        return (f"interval of {duration} s is longer than an hour; splitting it across "
                "hours would assume a load shape nobody measured")
    if start % HOUR + duration > HOUR:
        return ("interval straddles an hour boundary; splitting it would assume a load "
                "shape nobody measured")
    if value is None:
        return "value missing or not a plain decimal number"
    if value < 0:
        return "negative value for forward delta energy"
    subset = [f for f in _SUBSET_FIELDS
              if ir.find(ESPI + f) is not None and _int(ir.find(ESPI + f)) != 0]
    if subset:
        return (f"the reading is marked {'/'.join(subset)}: whether its value is the whole "
                "interval or one bucket's share is not determinable")
    if any(c is None or c not in QUALITY_NAMES for c in codes):
        return "ReadingQuality is not a defined QualityOfReading code"
    if codes & REFUSED_QUALITIES.keys():
        return REFUSED_QUALITIES[min(codes & REFUSED_QUALITIES.keys())]
    return None


def parse_green_button(raw: bytes, metering_point: Optional[str] = None) -> dict:
    """Hour rows plus every reason anything in the file was not turned into one.

    Pure: touches no database. `rows` carry exact sums (Decimal) converted to float, the
    metering point, and `source_ref` — JSON [host, path, atom id] of the UsagePoint, which
    the importer uses to tell a re-import from a different meter. `usage_points_if_named`:
    how many a metering_point would name, which is refused if more than one.
    """
    try:
        root = _parse_xml(raw)
    except XMLRefused as exc:
        raise GreenButtonError(str(exc))
    if root.tag != ATOM + "feed":
        raise GreenButtonError("the document is not an Atom <feed>, which is what a "
                               "Green Button Download My Data file is")
    ups, up_res, mrs, rts, blocks, seen = {}, {}, {}, {}, [], Counter()
    for el in root.findall(ATOM + "entry"):
        entry = _Entry(el)
        for res in entry.resources:
            kind = res.tag[len(ESPI):]
            if kind == "IntervalBlock":
                blocks.append((entry, res))
                continue
            if not entry.self_href or kind not in ("UsagePoint", "MeterReading",
                                                   "ReadingType"):
                continue
            seen[entry.self_href] += 1
            if kind == "UsagePoint":
                ups[entry.self_href], up_res[entry.self_href] = entry, res
            elif kind == "MeterReading":
                mrs[entry.self_href] = entry
            else:
                rts[entry.self_href] = res
    twice = sorted(h for h, n in seen.items() if n > 1)
    if twice:
        raise GreenButtonError(f"{twice[0]} is defined by {seen[twice[0]]} entries; which "
                               "one describes the data is unknowable, so none is read")
    atoms = Counter(source_identity(u.self_raw, u.atom_id)[2] for u in ups.values())
    shared = sorted(a for a, n in atoms.items() if a and n > 1)
    if shared:
        raise GreenButtonError(f"{atoms[shared[0]]} UsagePoints share the atom id "
                               f"{shared[0]}: one meter under two hrefs would be stored, "
                               "and counted, twice")

    readings, nameable = {}, set()    # nameable: the sources a metering_point would name
    for mr_self, mr in sorted(mrs.items()):
        rt_hits = sorted(h for h in mr.related if h in rts)
        up_hits = _parents(mr, ups, "MeterReading")
        up_self = up_hits[0] if len(up_hits) == 1 else None
        up = ups.get(up_self)
        source = source_identity(up.self_raw, up.atom_id) if up else None
        info = {"meter_reading": mr_self, "title": mr.title, "usage_point": up_self,
                "reading_type": rt_hits[0] if len(rt_hits) == 1 else None,
                "metering_point": None, "intervals": 0,
                "source_ref": json.dumps(list(source)) if source else None}
        readings[mr_self] = info
        kind, kind_refusal = _service_kind(up_res.get(up_self))
        if len(rt_hits) != 1 or kind_refusal:
            info.update(status="refused", reason=kind_refusal or f"linked to {len(rt_hits)}"
                        " ReadingTypes; without exactly one, the unit and direction are "
                        "unknown")
            continue
        status, reason, mult, default = _interpret(rts[rt_hits[0]], kind)
        info.update(status=status, reason=reason, power_of_ten_multiplier=mult,
                    default_quality=default)
        if status != "imported":
            continue
        nameable.add(up_self or mr_self)
        if not metering_point and source and not has_identity(source):
            info.update(status="refused", reason="the UsagePoint's href is host-relative and "
                        "it carries no atom id, so nothing identifies its meter across "
                        "files — another utility's meter would look identical. Name it "
                        "with metering_point")
            continue
        info["metering_point"] = metering_point or (derived_name(source) if source else None)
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
            has_default, default_code = info["default_quality"]
            if not flags and has_default:
                # usage.xsd: defaultQuality is the quality of every reading in the
                # series that does not state its own.
                codes = {default_code}
            if not codes:
                quality["not_reported"] += 1
            for c in codes:
                quality[QUALITY_NAMES.get(c, "unrecognised")] += 1
            placeable = start is not None and 0 <= start <= _LATEST
            reason = _interval_refusal(ir, start, duration, value, codes)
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
    source_of = {r["meter_reading"]: r["source_ref"] for r in readings.values()}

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
                "intervals": len(ivs), "source_ref": source_of[ivs[0][4]]})
            continue
        rejected.append({"metering_point": point, "hour_start": _iso(hour),
                         "intervals": len(ivs), "seconds_covered": covered,
                         "reason": reason})

    for r in readings.values():
        r.pop("default_quality", None)
    return {"rows": rows, "rejected_hours": rejected, "refused_intervals": refused,
            "readings": list(readings.values()), "unlinked_interval_blocks": unlinked_blocks,
            "intervals_read": intervals_read, "quality": dict(sorted(quality.items())),
            "usage_points_if_named": len(nameable)}
