"""Export a disclosure report as CSV or PDF.

The report is ALWAYS regenerated server-side from the immutable run (never built from a
payload the client posts back), so an exported document cannot contain figures the engine
would not itself produce. `BUILDERS` maps a framework key to the renderer that produces it,
and it is the ONE renderer: `GET /reports/<key>` calls it with the inputs FastAPI parsed
from its signature, and `/export/<key>` and `/compliance/<key>` call it with the same
query string read by that same signature (`services.report_inputs`). A document can
therefore not say something its report does not, which it did while each builder re-read
the parameters through its own copy of the route's defaults.

The PDF is a disclosure DOCUMENT — the framework's required fields laid out for a reader —
not a certification. It carries the same fail-closed verdict as the JSON: a report that is
not disclosure-ready is stamped DRAFT and lists what is missing, and every document states
that it is unverified. See `_DISCLAIMER`.
"""
import csv
import io
from typing import Any, Callable, Dict, Optional
from xml.sax.saxutils import escape as _escape

from sqlalchemy.orm import Session

from ..services.csv_cells import cell as _cell
from ..services.finite import sanitise as _sanitise
from ..services.report_inputs import (ReportInputError, owned, read_inputs,
                                      require_finite_positive, require_one_of)
from ..services.run_change import CANNOT_DETERMINE

# ---------------------------------------------------------------------------------------
# Builders: framework key -> callable(db, organisation_id, inputs) -> report payload, where
# `inputs` is what the report's route parsed — its declared query (and path) parameters,
# with the route's defaults, plus the narrative its POST form's body carried. A check the
# route makes on an input lives here, so the export and the checklist make it too.

_NO_RUN = "no calculation run exists"
_FINITE = "{} must be a finite number > 0"


def _b_secr(db, org, a):
    from .secr import secr_report
    require_finite_positive(a["intensity_denominator"], _FINITE.format("intensity_denominator"))
    return secr_report(db, org, **a)

def _b_sb253(db, org, a):
    from .sb253 import sb253_report
    return sb253_report(db, org, **a)

def _b_esrs(db, org, a):
    from .esrs_e1 import esrs_e1_report
    from ..services.dates import require_instant
    require_finite_positive(a["net_revenue_millions"], _FINITE.format("net_revenue_millions"))
    if a["credits_as_of"] is not None:          # compared as an instant, stated in UTC
        a = {**a, "credits_as_of":
             require_instant(a["credits_as_of"], "credits_as_of").isoformat()}
    return esrs_e1_report(db, org, **a)

def _b_issb(db, org, a):
    from .issb_s2 import issb_s2_report
    return issb_s2_report(db, org, **a)

def _b_gri(db, org, a):
    from .gri import gri_report
    require_finite_positive(a["intensity_denominator"], _FINITE.format("intensity_denominator"))
    days = a["intensity_denominator_period_days"]
    if days is not None and days <= 0:
        raise ReportInputError(
            "intensity_denominator_period_days must be a positive number of days")
    return gri_report(db, org, **a)

def _b_cdp(db, org, a):
    from .cdp import cdp_export
    require_finite_positive(a["intensity_denominator"], _FINITE.format("intensity_denominator"))
    return cdp_export(db, org, **a)

def _b_tcfd(db, org, a):
    from .tcfd import tcfd_report
    return tcfd_report(db, org, **a)

def _b_csddd(db, org, a):
    from .csddd import csddd_report
    return csddd_report(db, org, **a)

def _b_scope3(db, org, a):
    from .scope3 import scope3_inventory_report
    return scope3_inventory_report(db, org, **a)

def _b_esos(db, org, a):
    from .compliance_extra import esos_report
    return esos_report(db, org, **a)

def _b_ets(db, org, a):
    from .compliance_extra import ets_mrv_report
    require_one_of(a["scheme"], ("EU ETS", "UK ETS"), "scheme must be 'EU ETS' or 'UK ETS'")
    return ets_mrv_report(db, org, **a)

def _b_taxonomy(db, org, a):
    from .compliance_extra import taxonomy_report
    return taxonomy_report(db, org, **a)

def _b_cbam(db, org, a):
    from .cbam import cbam_declaration
    return cbam_declaration(db, org, **a)

def _b_ecovadis(db, org, a):
    from .ecovadis import ecovadis_readiness
    require_finite_positive(a["intensity_denominator"], "intensity_denominator must be finite > 0")
    return ecovadis_readiness(db, org, **a)

def _b_pcaf(db, org, a):
    from ..services.pcaf import portfolio_financed
    from ..services.dates import canonical_day
    return portfolio_financed(db, org, **{**a, "as_of": canonical_day(a["as_of"], "as_of")})

def _b_sfdr(db, org, a):
    from .sfdr_pai import sfdr_pai_report
    require_finite_positive(a["portfolio_value_millions"],
                            "portfolio_value_millions must be finite > 0")
    return sfdr_pai_report(db, org, **a)

def _b_sbti(db, org, a):
    from ..models import EmissionsTarget
    from .sbti import sbti_report
    owned(db, EmissionsTarget, a["target_id"], org, "target")
    return sbti_report(db, org, **a)

def _b_14064_2(db, org, a):
    import math
    from .iso_14064_2 import iso_14064_2_report
    if a["leakage_tco2e"] is not None and not math.isfinite(a["leakage_tco2e"]):
        raise ReportInputError("leakage_tco2e must be a finite number")
    return iso_14064_2_report(db, org, **a)

# The three below resolve the run themselves. With no run_id and no run yet, each says so
# in a 200, as every other run-scoped report does; an explicit run_id that is not this
# organisation's raises `RunNotFound` (404) in `_resolve_run`.

def _b_neutrality(db, org, a):
    from .summary import _resolve_run
    from ..services.neutrality import neutrality_assessment
    require_one_of(a["basis"], ("location", "market"), "basis must be location|market")
    run = _resolve_run(db, org, a["run_id"])
    if run is None:     # its verdicts as over a run: no claim, and neutrality undetermined
        return {"framework": "ISO 14068-1 carbon neutrality", "basis": a["basis"],
                "disclosure_ready": False, "neutral": None,
                "neutral_within_tolerance_only": None, "claim_supportable": False,
                "iso14068_conformant_claim": False, "blockers": [_NO_RUN]}
    return neutrality_assessment(db, org, run, basis=a["basis"])

def _b_removals(db, org, a):
    from .summary import _resolve_run
    from ..services.removals import removals_completeness
    framework = "GHG Protocol Land Sector & Removals"
    run = _resolve_run(db, org, a["run_id"])
    if run is None:
        return {"framework": framework, "disclosure_ready": False, "blockers": [_NO_RUN]}
    g = removals_completeness(db, run, statement=True)
    # Over a run that is no sound measurement of the boundary declared now the gross is not
    # known, as in neutrality: null, with the reasons in `blockers`, and what the run itself
    # holds under its own name. It was printed as the gross beside the refusal.
    gross = None if g["run_integrity_blockers"] else run.total_co2e
    return {
        "framework": framework,
        "disclosure_ready": bool(g.get("assessable")) and not g.get("blockers"),
        "blockers": g.get("blockers", []), "warnings": g.get("warnings", []),
        "gross_emissions_kg": gross,
        "run_total_kg": run.total_co2e,
        "inventory_removals_kg": run.total_removals_co2e,
        "reversed_kg": run.removals_reversed_co2e,
        "net_removals_kg": g.get("net_removals_kg"),
        "net_emissions_after_removals_kg": (
            gross - g.get("net_removals_kg", 0.0)
            if gross is not None and run.total_removals_co2e is not None else None),
        "note": "Removals are reported SEPARATELY from gross emissions (never netted); "
                "net is derived. Distinct from purchased offset credits.",
        "run": {"id": run.id},
    }

def _b_assurance(db, org, a):
    from .summary import _resolve_run
    from ..services.assurance import readiness_assessment
    from ..services.assurance_standards import applicable_standards
    run = _resolve_run(db, org, a["run_id"])
    if run is None:     # its verdict is `ready`; no check ran, and the period is unknown
        return {"framework": "Assurance readiness", "ready": False, "checks": None,
                "assurance_standard": applicable_standards(None), "blockers": [_NO_RUN]}
    return {"framework": "Assurance readiness", **readiness_assessment(db, run)}

def _b_tnfd(db, org, a):
    from ..services.nature import leap_assessment
    return leap_assessment(db, org)

def _b_sbtn(db, org, a):
    from ..services.nature import sbtn_report
    return sbtn_report(db, org)

# An assessment's reports answer another organisation's id, or a missing one, with the
# 404 LCA's does: EPD, RICS and PEF answered a 200 whose body said "not found".
def _assessment(db, org, a):
    from ..models import LcaAssessment
    return owned(db, LcaAssessment, a["assessment_id"], org, "assessment")

def _b_lca(db, org, a):
    from ..services.lca import compute_assessment
    return compute_assessment(db, _assessment(db, org, a))

def _b_epd(db, org, a):
    from .epd import epd_report
    _assessment(db, org, a)
    return epd_report(db, org, **a)

def _b_rics(db, org, a):
    from .rics import rics_report
    _assessment(db, org, a)
    return rics_report(db, org, **a)

def _b_pef(db, org, a):
    from .pef import pef_report
    _assessment(db, org, a)
    return pef_report(db, org, **a)


BUILDERS: Dict[str, Callable[[Session, int, dict], dict]] = {
    "secr": _b_secr, "sb253": _b_sb253, "esrs_e1": _b_esrs, "issb_s2": _b_issb,
    "gri": _b_gri, "cdp": _b_cdp, "tcfd": _b_tcfd, "csddd": _b_csddd,
    "scope3_inventory": _b_scope3, "removals": _b_removals, "neutrality": _b_neutrality,
    "assurance_readiness": _b_assurance, "esos": _b_esos, "ets_mrv": _b_ets,
    "eu_taxonomy": _b_taxonomy, "cbam": _b_cbam, "ecovadis": _b_ecovadis,
    "pcaf": _b_pcaf, "sfdr_pai": _b_sfdr, "sbti": _b_sbti, "iso_14064_2": _b_14064_2,
    "tnfd": _b_tnfd, "sbtn": _b_sbtn,
    "lca": _b_lca, "epd": _b_epd, "rics": _b_rics, "pef": _b_pef,
}


def render(key: str, db: Session, organisation_id: int, inputs: dict) -> dict:
    """The report `key` over parsed `inputs`, as its route, export and checklist all give
    it: a figure in it that is not finite is null, and the report says why and is not
    ready (services/finite.sanitise), so no document prints inf or files over it."""
    return _sanitise(BUILDERS[key](db, organisation_id, inputs), document=True)


def build_report(db: Session, organisation_id: int, key: str, params: dict) -> dict:
    """The report for `params` as its route would read them (a query string, values as
    strings or already typed), rendered by the route's own renderer."""
    if key not in BUILDERS:
        raise KeyError(key)
    return render(key, db, organisation_id, read_inputs(key, params))


def build_with_compliance(db: Session, organisation_id: int, key: str, params: dict) -> dict:
    """The report plus its required-data checklist, so exports carry the completeness
    evidence rather than only the figures."""
    from .compliance import evaluate
    payload = build_report(db, organisation_id, key, params)
    payload = dict(payload)
    payload["required_data_check"] = evaluate(key, payload)
    return payload


# ---------------------------------------------------------------------------------------
# CSV

_SKIP_IN_CSV = {"guidance"}          # inline framework guidance is reference text, not data


def _flatten(obj: Any, prefix: str = "", out: Optional[list] = None) -> list:
    """Flatten a report payload to (path, value) rows — one row per leaf."""
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not prefix and k in _SKIP_IN_CSV:
                continue
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(obj, (list, tuple)):
        if not obj:
            out.append((prefix, ""))
        for i, v in enumerate(obj):
            _flatten(v, f"{prefix}[{i}]", out)
    else:
        out.append((prefix, "" if obj is None else obj))
    return out


def to_csv(payload: dict) -> str:
    """Report as CSV: section, field, value — one leaf per row, stable order.

    A flat long format (rather than a guessed wide table) because report payloads are deeply
    nested and differ per framework; this keeps every field addressable in a spreadsheet,
    and every column goes through `csv_cells.cell` so none is a formula it would execute.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["section", "field", "value"])
    for path, value in _flatten(payload):
        head, _, tail = path.partition(".")
        w.writerow([_cell(head), _cell(tail or head), _cell(value)])
    return buf.getvalue()


# ---------------------------------------------------------------------------------------
# PDF

_DISCLAIMER = (
    "This document was generated automatically from an immutable calculation run. It is "
    "NOT an independently verified or assured statement, and it is not legal or regulatory "
    "advice. Figures must be reviewed — and where the framework requires it, assured — "
    "before filing. Sections the platform does not produce are listed under Scope limitations."
)

# Payload keys that hold the headline figures, in the order we like to show them.
_FIGURE_BLOCKS = [
    ("emissions_tco2e", "Emissions (tCO2e)"),
    ("e1_6_gross_ghg_emissions_tco2e", "E1-6 Gross GHG emissions (tCO2e)"),
    ("ghg_emissions_tco2e", "GHG emissions (tCO2e)"),
    ("quantification_tco2e", "Quantification (tCO2e)"),
    ("energy_use_kwh", "Energy use (kWh)"),
    ("e1_5_energy_consumption", "E1-5 Energy consumption"),
    ("intensity_ratio", "Intensity ratio"),
    ("gri_305_1_scope1", "GRI 305-1 Scope 1"),
    ("gri_305_2_scope2", "GRI 305-2 Scope 2"),
    ("gri_305_3_scope3", "GRI 305-3 Scope 3"),
]

# Statements the preparer supplied, printed as given: whose assurance an SB 253 filing
# rests on, and which project an ISO 14064-2 assertion is about and why its baseline is
# the baseline. The CSV carried them and the PDF, the document that is filed, did not.
# Their text is the preparer's, so it is escaped rather than read as markup.
_STATEMENT_BLOCKS = [
    ("assurance", "Assurance"),
    ("project", "Project"),
]

_LIMITATION_KEYS = [
    ("not_covered", "Not covered"),
    ("not_produced", "Not produced"),
    ("requirements_not_produced", "Requirements not produced"),
    ("narrative_disclosures_not_produced", "Narrative disclosures not produced"),
    ("exclusions", "Exclusions"),
]


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        if v and abs(v) < 5e-7:          # six decimals would print it as 0
            return f"{v:.6g}"
        return f"{v:,.6f}".rstrip("0").rstrip(".") if v else "0"
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return "" if v is None else str(v)


def to_pdf(payload: dict, *, framework_label: str, organisation: str,
           generated_at: str, framework_key: Optional[str] = None) -> bytes:
    """Render the report as a disclosure document.

    Layout: title + status verdict, blockers (if not ready), the framework's reported
    figures, methodology, scope limitations, then the disclaimer. Requires reportlab.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
                                    ListFlowable, ListItem)

    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Title"], fontSize=18, spaceAfter=4, alignment=0)
    sub = ParagraphStyle("sub", parent=ss["Normal"], fontSize=9.5, textColor=colors.HexColor("#5f6f68"))
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, spaceBefore=14, spaceAfter=6)
    body = ParagraphStyle("body", parent=ss["Normal"], fontSize=9.5, leading=13)
    small = ParagraphStyle("small", parent=ss["Normal"], fontSize=8, leading=11,
                           textColor=colors.HexColor("#5f6f68"))
    note = ParagraphStyle("note", parent=body, fontName="Helvetica-Oblique")

    def _p(text, style=body):
        # Payload text is data (a preparer's unit, a jurisdiction, an activity category,
        # a name), never markup: read as markup, a "<" in it made the filed document a
        # 500 where the route answered 200, or dropped what the route reported.
        return Paragraph(_escape(str(text)), style)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title=f"{framework_label} — {organisation}",
                            author="Carbon Platform",
                            leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=16 * mm, bottomMargin=16 * mm)
    story = []

    story.append(_p(framework_label, h1))
    story.append(Paragraph(
        f"Disclosure report · Organisation: <b>{_escape(organisation)}</b><br/>"
        f"Generated {_escape(generated_at)}", sub))
    story.append(Spacer(1, 10))

    # --- Verdict, carried through from the same fail-closed gate as the JSON. ---
    # Every WHOLE-DOCUMENT readiness key, listed explicitly. Four frameworks minted
    # their own key and the banner never learned them, so an ESOS/ETS/CBAM/EcoVadis PDF
    # that was NOT ready printed the neutral grey "INFORMATION REPORT" instead of the red
    # DRAFT stamp — the fail-closed gate held in the JSON and was lost on the way to the
    # artefact a human actually files. The list is compliance.READINESS_KEYS, which the
    # required-data checklist reads too, so the banner and the checklist never disagree.
    from .compliance import report_readiness
    ready = report_readiness(payload)
    # A report whose verdict is not a disclosure verdict says it in its own words, and
    # every blocker and warning it gives, at any depth, is printed: a blocker anywhere
    # is a document that cannot be filed as it stands (app/services/filed_document.py).
    from ..services.filed_document import (OWN_VERDICTS, check_rows, holds_reasons, notes,
                                           reasons)
    blockers, warnings = reasons(payload)
    on_blockers, on_warnings = notes(payload)
    own = OWN_VERDICTS.get(framework_key or "")
    if own and isinstance(payload.get(own[0]), bool):
        ready = payload[own[0]]
        banner = own[1] if ready else own[2]
    elif ready is True:
        banner = "DISCLOSURE-READY"
    elif ready is False or blockers:
        ready, banner = False, "DRAFT — NOT DISCLOSURE-READY"
    else:
        banner = "INFORMATION REPORT"
    bg = colors.HexColor({True: "#dcfce7", False: "#fee2e2"}.get(ready, "#f0f4f2"))
    t = Table([[Paragraph(f"<b>{banner}</b>", body)]], colWidths=[doc.width])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), bg),
                           ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cfd9d4")),
                           ("PADDING", (0, 0), (-1, -1), 8)]))
    story.append(t)

    # Under a verdict that it is ready, the blockers the report gives beside it are not
    # outstanding before filing: the report reached that verdict with them (CSDDD's
    # trajectory blockers, which its note says do not affect input readiness).
    for heading, items, said in (
            ("Blockers outside this verdict" if ready is True
             else "Outstanding items before this can be filed", blockers, on_blockers),
            ("Warnings", warnings, on_warnings)):
        if items:
            story.append(Paragraph(heading, h2))
            story.append(ListFlowable([ListItem(_p(x)) for x in items],
                                      bulletType="bullet", start="•", leftIndent=12))
            story += [_p(f"Note — {n}", note) for n in said]

    if payload.get("report_scope"):
        story.append(Paragraph("Scope of this report", h2))
        story.append(_p(payload["report_scope"]))

    # --- Reported figures. ---
    def _table(rows, title):
        if not rows:
            return
        # The derivation sub-tables sit under their own figure heading, so they pass
        # None rather than repeating it above every worked calculation.
        if title:
            story.append(Paragraph(title, h2))
        # splitInRow: a cell taller than a page (an unbroken reference, a long
        # narrative) continues on the next one; refused, it made the PDF a 500.
        tb = Table([["Field", "Value"]] + rows, colWidths=[doc.width * 0.55, doc.width * 0.45],
                   splitInRow=1)
        tb.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f4f2")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#5f6f68")),
            ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#e2e8e4")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(tb)

    shown = False
    for key, title in _FIGURE_BLOCKS:
        block = payload.get(key)
        if isinstance(block, dict):
            # A warning on the block is printed above, under Warnings, and not here again.
            # A figure the block withholds, with its `reason`: an empty cell reads as one
            # the document forgot.
            # Any status of the block counts: ISO 14064-2 gives one for each basis and each
            # net, and a reason that is empty has nothing to state.
            withheld = any(v == CANNOT_DETERMINE for k, v in block.items()
                           if k.endswith("status"))
            rows = [[_p(k.replace("_", " ")),
                     _p("not stated" if v is None and withheld
                        and not k.endswith(("reason", "reason_code")) else _fmt(v))]
                    for k, v in block.items()
                    if not isinstance(v, (dict, list)) and not holds_reasons(k)]
            if rows:
                _table(rows, title)
                shown = True

    # Fall back to top-level scalars so a framework with an unusual shape still shows figures.
    if not shown:
        rows = [[_p(k.replace("_", " ")), _p(_fmt(v))]
                for k, v in payload.items()
                if isinstance(v, (int, float, str, bool))
                and k not in ("framework", "report_scope", "methodology",
                              "methodology_statement", "disclosure_ready", "filing_ready", "ok")]
        _table(rows[:40], "Reported values")

    _table([[_p(name), _p(said)] for name, said in check_rows(payload)], "Checks")

    for key, title in _STATEMENT_BLOCKS:
        block = payload.get(key)
        if isinstance(block, dict):
            _table([[_p(k.replace("_", " ")), _p(_fmt(v))]
                    for k, v in block.items() if not isinstance(v, (dict, list))], title)

    # --- Assumed scopes. This is the document that gets FILED, so the caveat has to be
    # printed beside the figures it qualifies: where a category was unrecognised, which
    # scope those emissions sit in is a machine guess, not a preparer's classification.
    _sa = payload.get("scope_assumptions")
    if isinstance(_sa, dict) and _sa.get("assumed_scope3_by_category"):
        story.append(Paragraph("Assumed scope classification", h2))
        story.append(Paragraph(
            "Unrecognised categories defaulted to Scope 3 (activity count): "
            + ", ".join(f"<b>{_escape(str(k))}</b> — {_escape(str(v))}" for k, v in
                        sorted(_sa["assumed_scope3_by_category"].items())), body))
        story.append(Paragraph(f"<i>{_escape(str(_sa.get('note', '')))}</i>", body))

    # --- How each figure was arrived at. The point of the section is reperformance:
    # an assurer should be able to rebuild every number from what is printed here.
    dvs = payload.get("derivations") or {}
    if dvs.get("figures"):
        story.append(Paragraph("How these figures were calculated", h2))
        story.append(_p(dvs.get("note", "")))
        if dvs.get("independently_verified"):
            story.append(_p(
                "Independently verified (checked against a separately derived value, so "
                "these fail on bad data): " + ", ".join(dvs["independently_verified"])))
        if dvs.get("warning"):
            story.append(Paragraph(f"<b>{_escape(str(dvs['warning']))}</b>", body))
        for d in dvs["figures"]:
            unit = f" {d['unit']}" if d.get("unit") else ""
            said = "not stated" if d.get("reported") is None else _fmt(d["reported"]) + unit
            story.append(Paragraph(f"<b>{_escape(str(d['figure']))}</b> = "
                                   f"{_escape(said)}", body))
            drows = []
            if d.get("basis"):
                drows.append([Paragraph("basis", body), _p(d["basis"])])
            for t in d.get("terms", []):
                lbl = t["label"] + (f"  [{t['count']} record(s)]"
                                    if t.get("count") is not None else "")
                drows.append([_p(lbl), _p(_fmt(t.get("value")))])
            if d["operation"] not in ("stated", "alternatives", "blocked"):
                drows.append([Paragraph("<b>=</b>", body),
                              Paragraph(f"<b>{_escape(str(d['expression']))}</b>", body)])
            elif d["operation"] == "alternatives":
                drows.append([Paragraph("", body),
                              Paragraph("<i>alternative measurements of the same "
                                        "quantity — never added</i>", body)])
            if drows:
                _table(drows, None)
            # A blocked figure's `note` and `reconciliation_error` carry the same text,
            # so printing both said it twice.
            if d.get("note") and d["operation"] != "blocked":
                story.append(Paragraph(f"<i>{_escape(str(d['note']))}</i>", body))
            if not d.get("reconciles"):
                _err = d.get("reconciliation_error") or "this figure could not be reconciled"
                story.append(Paragraph(f"<b>{_escape(str(_err))}</b>", body))

    method = payload.get("methodology_statement") or payload.get("methodology")
    if method:
        story.append(Paragraph("Methodology", h2))
        story.append(_p(method))

    # --- Scope limitations: what this platform does NOT produce for this framework. ---
    lim_rows = []
    for key, title in _LIMITATION_KEYS:
        vals = payload.get(key)
        if isinstance(vals, list) and vals:
            for v in vals:
                lim_rows.append(f"<b>{title}:</b> {_escape(v if isinstance(v, str) else _fmt(v))}")
    if lim_rows:
        story.append(Paragraph("Scope limitations", h2))
        story.append(ListFlowable([ListItem(Paragraph(x, body)) for x in lim_rows[:40]],
                                  bulletType="bullet", start="•", leftIndent=12))

    # --- Required-data checklist: does this document carry what the framework asks for? ---
    chk = payload.get("required_data_check") or {}
    if chk.get("assessable"):
        story.append(Paragraph("Required-data checklist", h2))
        story.append(_p(chk.get("verdict", "")))
        rows = [[Paragraph(f"<b>{_escape(str(r['ref']))}</b><br/>"
                           f"{_escape(str(r['requirement']))}", body),
                 _p({"present": "Present",
                     "missing": "MISSING",
                     "preparer_must_supply": "You must supply",
                     "requires_independent_assurance": "Independent assurance",
                     }.get(r["status"], r["status"]))]
                for r in chk.get("requirements", [])]
        _table(rows, f"Coverage of required disclosures "
                     f"({chk.get('data_fields_present')}/{chk.get('required_data_fields')} "
                     f"platform fields present)")

        thr = chk.get("thresholds") or []
        if thr:
            trows = [[_p(t["metric"]),
                      _p(f"{_fmt(t['actual'])} {t.get('unit','')}"),
                      _p(f"{_fmt(t['required'])} {t.get('unit','')}"),
                      _p(t["explanation"])] for t in thr]
            story.append(Paragraph("Thresholds — achieved vs required", h2))
            tt = Table([["Metric", "Achieved", "Required", "Gap"]] + trows,
                       colWidths=[doc.width * .28, doc.width * .18, doc.width * .18,
                                  doc.width * .36])
            tt.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f4f2")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#5f6f68")),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#e2e8e4")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"), ("PADDING", (0, 0), (-1, -1), 5)]))
            story.append(tt)
        story.append(_p(chk.get("scope_note", ""), small))

    run = payload.get("run") or {}
    if isinstance(run, dict) and run.get("id"):
        story.append(Paragraph("Traceability", h2))
        story.append(_p(
            f"Generated from immutable calculation run #{run.get('id')}"
            + (f", created {run.get('created_at')}" if run.get("created_at") else "")
            + (f", GWP set {run.get('gwp_set')}" if run.get("gwp_set") else "")
            + ". Recalculating creates a new run; this one is unchanged and reproducible."))

    story.append(Spacer(1, 14))
    story.append(Paragraph(_DISCLAIMER, small))

    doc.build(story)
    return buf.getvalue()
