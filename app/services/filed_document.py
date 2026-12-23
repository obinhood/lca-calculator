"""What the filed document carries of its report: the verdict, in the report's own words,
and every reason the report gives for it.

The JSON and the CSV carry a whole payload; the PDF lays out a part of it. Its verdict
banner read seven readiness keys and its "outstanding items" read `blockers`, so what a
report said anywhere else never reached the document a human files (measured on the
tree this was fixed on):

  * assurance readiness publishes its verdict as `ready`, and the reasons as `checks`:
    the PDF stamped every one INFORMATION REPORT and printed none of the checks;
  * neutrality warns in `claim_warnings` ("NOT neutral: ... residual remains") and
    refuses a market basis in `scope2_residual_mix_blockers`;
  * CSDDD nests its inventory's blockers at `article_22_carbon_inputs.ghg_inventory`,
    TCFD names them `metrics_and_targets_b_quantitative_blockers`: an organisation with
    no run filed both under the neutral banner with no outstanding item at all;
  * SB 253 (a Scope 2 residual mix not on file), ESRS E1 and the Scope 3 inventory (no
    sector prior), TNFD (sites with nothing recorded) and ISO 14064-2 (the double-
    counting warning) warn below the top level, and their PDFs said nothing of it.

`reasons` is the one reading of a payload's blockers and warnings, at any depth and
under any name that says so: the same rule `tests/test_ready_implies_derivable.py`
reads blockers by. A key says so in its last word: `blockers_note` is the report's prose
ABOUT the blockers beside it (CSDDD: "these do not affect target-INPUT readiness"), and
read as a blocker it was filed as one more outstanding item. `notes` reads it as a note.
"""
from typing import Any, Dict, List, Optional, Tuple

# A report whose whole-document verdict is not a disclosure verdict, with the words its
# banner says it in. Assurance readiness is ready for an ENGAGEMENT, not for filing:
# stamping it DISCLOSURE-READY would claim what it does not.
OWN_VERDICTS: Dict[str, Tuple[str, str, str]] = {
    "assurance_readiness": ("ready", "READY FOR ASSURANCE", "NOT READY FOR ASSURANCE"),
    # CSDDD's verdict is on the carbon INPUTS to an Article 22 plan: the report says it
    # is neither the plan nor an assertion of compliance. Read by no banner key, it was
    # stamped DRAFT over inputs it called ready (a nested trajectory blocker decided).
    "csddd": ("climate_transition_plan_carbon_inputs_ready",
              "ARTICLE 22 CARBON INPUTS READY", "ARTICLE 22 CARBON INPUTS NOT READY"),
}

# The top-level keys a whole document's readiness is read by, first found wins (the PDF
# banner, and `finite.sanitise` when a figure is lost). Not `endswith("_ready")`: tcfd and
# pef publish top-level SUB-verdicts, one criterion each.
READINESS_KEYS = ("disclosure_ready", "filing_ready", "report_ready", "declaration_ready",
                  "assessment_ready", "submission_ready", "ok")

_KINDS = ("blocker", "warning")


def _kind(key: Any) -> Optional[str]:
    """Which of the two the key holds, read from its last word: `claim_warnings` and
    `double_counting_warning` hold reasons, `blockers_note` holds none."""
    last = str(key).lower().rsplit("_", 1)[-1]
    return next((t for t in _KINDS if last in (t, f"{t}s")), None)


def _where(path: Tuple[str, ...]) -> str:
    keys = list(path)
    if keys and keys[-1] in ("blockers", "warnings"):
        keys = keys[:-1]
    return " › ".join(k.replace("_", " ") for k in keys)


def reasons(payload: Any) -> Tuple[List[str], List[str]]:
    """(blockers, warnings): every string the payload holds under a key naming blockers
    or warnings, at any depth, each once, shallowest first. One found anywhere but a
    top-level `blockers` or `warnings` list is prefixed with where it was found."""
    found: Dict[str, List[str]] = {k: [] for k in _KINDS}
    seen: Dict[str, set] = {k: set() for k in _KINDS}
    level = [((), payload)]
    while level:
        deeper = []
        for path, obj in level:
            items = obj.items() if isinstance(obj, dict) else (
                ((None, v) for v in obj) if isinstance(obj, (list, tuple)) else ())
            for k, v in items:
                at = path if k is None else (*path, str(k))
                kind = None if k is None else _kind(k)
                texts = [v] if isinstance(v, str) else (
                    [x for x in v if isinstance(x, str)] if isinstance(v, (list, tuple))
                    else [])
                for text in (texts if kind else ()):
                    if text not in seen[kind]:
                        seen[kind].add(text)
                        where = "" if at in (("blockers",), ("warnings",)) else _where(at)
                        found[kind].append(f"{where}: {text}" if where else text)
                if isinstance(v, (dict, list, tuple)):
                    deeper.append((at, v))
        level = deeper
    return found["blocker"], found["warning"]


def notes(payload: Any) -> Tuple[List[str], List[str]]:
    """(on blockers, on warnings): the prose a report gives beside a non-empty list of
    them, under `<that key>_note`, prefixed with where it was found, shallowest first."""
    found: Dict[str, List[str]] = {k: [] for k in _KINDS}
    level = [((), payload)]
    while level:
        deeper = []
        for path, obj in level:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    of = str(k)[:-len("_note")] if str(k).endswith("_note") else None
                    if of and _kind(of) and isinstance(v, str) and v and obj.get(of):
                        where = _where((*path, of))
                        found[_kind(of)].append(f"{where}: {v}" if where else v)
                deeper += [((*path, str(k)), v) for k, v in obj.items()]
            elif isinstance(obj, (list, tuple)):
                deeper += [(path, v) for v in obj]
        level = deeper
    return found["blocker"], found["warning"]


def check_rows(payload: dict) -> List[Tuple[str, str]]:
    """The criteria a report checked, as printed: (check, "Pass|FAIL — detail (criterion)")."""
    rows = []
    for c in payload.get("checks") or []:
        if isinstance(c, dict) and "check" in c:
            said = f"{'Pass' if c.get('pass') else 'FAIL'} — {c.get('detail') or ''}"
            rows.append((str(c["check"]).replace("_", " "),
                         said + (f" ({c['criterion']})" if c.get("criterion") else "")))
    return rows
