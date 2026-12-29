"""The report page and the footprint page show what a report warns of.

The page read `blockers` alone. A report that is ready with a caveat showed none, while its
JSON and its PDF carry it: carbon neutrality read "Disclosure-ready" over a `claim_warnings` of
"NOT neutral: 59.985432821 tCO2e residual remains", and the footprint page showed the
coverage's warning and none of the Scope 2, consolidation or Scope 3 ones of the same summary.

The pages are driven (tests/spa_drive.mjs) over payloads shaped as the API answers them.
"""
import json
import re

from app.reports.compliance import READINESS_KEYS
from app.services.filed_document import OWN_VERDICTS, reasons
from tests.spa_source_util import SRC
from tests.test_spa_said import drive

BOTH = ("305-5: the base period 'FY2024' (2024-02-01..2025-01-31) and the reporting period "
        "'FY2025' (2025-01-01..2025-12-31) both hold the 31 days 2025-01-01..2025-01-31: what "
        "was emitted on them is counted in both totals")
LACKS = ("reporting period 2 restates period 1, which is frozen and holds 2 removals of 7.0 t "
         "that period 2 does not: no figure of this run counts them")
UNPRICED = "Scope 2 (market GB / 2025): no residual mix is on file"
BLOCKED = "run 5 is stale: compute a new one"

# What is on the page that opens the report `name` and generates it as `payload`: the badge,
# and each notice as [class, heading, its lines]: one that lists something, or says it does.
REPORT = """
  const notices = () => root.all((e) => e.className.split(" ").includes("callout"))
    .filter((e) => e.all((x) => x.localName === "li").length || said(e).includes("to check"))
    .map((e) => [e.className, said(e.all((x) => x.localName === "b")[0]),
                 e.all((x) => x.localName === "li").map(said)]);
  const report = async (name, key, payload) => {
    await open(null); await open("Reports");
    await press(said(root.all((e) => e.localName === "button" && said(e).startsWith(name))[0]));
    await press("Generate report");
    await read(`/reports/${key}`, payload);
    const badge = root.all((e) => e.localName === "span" && /ready/i.test(said(e))
      && e.className.startsWith("badge")).map((e) => [e.className, said(e)]);
    return { badge, notices: notices() };
  };
"""
READY, NOT_READY = ["badge ok", "✓ Disclosure-ready"], ["badge warn", "Not ready yet"]
MISSING = "What's missing before this can be filed"


def test_a_ready_report_with_a_warning_is_ready_and_shows_it():
    out = drive(REPORT + f"""
      const lacks = {{ removals_not_carried: {LACKS!r} }};
      return {{
        gri: await report("GRI 305", "gri", {{ disclosure_ready: true, blockers: [],
          warnings: [{BOTH!r}] }}),
        neutral: await report("Carbon neutrality", "neutrality", {{ disclosure_ready: true,
          blockers: [], claim_warnings: ["NOT neutral: 60 tCO2e residual remains"] }}),
        // The restated year's text, at each depth a report holds it, and twice in one.
        e1: await report("CSRD ESRS E1", "esrs_e1", {{ disclosure_ready: true, blockers: [],
          e1_7_removals_and_credits: {{ inventory_removals: lacks }},
          e1_6_scope3_screening: {{ warnings: ["no sector prior was applied"] }} }}),
        s2: await report("ISSB IFRS S2", "issb_s2", {{ disclosure_ready: true, blockers: [],
          ghg_emissions_tco2e: lacks, again: {{ ghg: lacks }} }}),
        tcfd: await report("TCFD", "tcfd", {{ pillars: [{{ recommended_disclosures: [
          {{ name: "a" }}, {{ ghg_emissions_tco2e: lacks }}] }}] }}),
      }};""")
    ready = "Ready, with something to check"
    assert out["gri"] == {"badge": [READY], "notices": [["callout warn", ready, [BOTH]]]}
    assert out["neutral"] == {"badge": [READY], "notices": [
        ["callout warn", ready, ["NOT neutral: 60 tCO2e residual remains"]]]}
    assert out["e1"] == {"badge": [READY], "notices": [
        ["callout warn", ready, ["no sector prior was applied", LACKS]]]}
    assert out["s2"] == {"badge": [READY], "notices": [["callout warn", ready, [LACKS]]]}
    # A report with no verdict of its own is not called ready.
    assert out["tcfd"] == {"badge": [], "notices": [
        ["callout warn", "Something to check", [LACKS]]]}


def test_the_page_reads_a_verdict_under_every_name_the_server_gives_it():
    """The page knew two of the seven names, so CDP, ESOS, EPD and EcoVadis had no badge, ready
    or not. The names and the two reports with a verdict of another kind are the server's."""
    source = (SRC / "frameworks.ts").read_text()
    listed = source.split("const VERDICTS = [", 1)[1].split("]", 1)[0]
    assert tuple(re.findall(r'"(\w+)"', listed)) == READINESS_KEYS
    named = [*[("GRI 305", "gri", k) for k in READINESS_KEYS],
             ("Assurance readiness", "assurance_readiness", OWN_VERDICTS["assurance_readiness"][0]),
             ("EU CSDDD", "csddd", OWN_VERDICTS["csddd"][0])]
    assert len(OWN_VERDICTS) == 2
    out = drive(REPORT + f"""
      const badges = [];
      for (const [name, key, verdict] of {json.dumps(named)}) for (const ready of [true, false])
        badges.push((await report(name, key, {{ [verdict]: ready, blockers: [] }})).badge);
      // A part of a report that is ready is not the report.
      badges.push((await report("TCFD", "tcfd", {{ metrics_and_targets_b_quantitative_ready: true,
        ready: true, blockers: [] }})).badge);
      return badges;""")
    assert out == [
        *[[READY], [NOT_READY]] * len(READINESS_KEYS),
        [["badge ok", "✓ Ready for assurance"]], [["badge warn", "Not ready for assurance"]],
        [["badge ok", "✓ Article 22 carbon inputs ready"]],
        [["badge warn", "Article 22 carbon inputs not ready"]], []]


def test_a_blocked_report_shows_its_blockers_and_apart_from_them_its_warnings():
    out = drive(REPORT + f"""
      return await report("GRI 305", "gri", {{ disclosure_ready: false, blockers: [{BLOCKED!r}],
        warnings: [{BOTH!r}, {BLOCKED!r}, {BOTH!r}],
        scope2: {{ residual_mix: {{ blockers: ["held below"], warnings: [{UNPRICED!r}] }} }} }});""")
    # What is said as a blocker is not said again as something to check.
    assert out == {"badge": [NOT_READY], "notices": [
        ["callout bad", MISSING, [BLOCKED]],
        ["callout warn", "Something to check", [BOTH, UNPRICED]]]}


def test_the_reasons_of_a_report_that_holds_them_further_down_are_shown():
    """CSDDD and TCFD list no blockers of their own, only those of the inventory and the target
    they are made of. Beside a verdict that is ready they are to check, as its PDF has them."""
    out = drive(REPORT + f"""
      const csddd = (ready, blockers) => ({{ article_22_carbon_inputs: {{
          ghg_inventory: {{ ready, blockers }},
          science_based_targets: {{ trajectory: {{ blockers, warnings: [{UNPRICED!r}] }} }} }},
        climate_transition_plan_carbon_inputs_ready: ready }});
      return [
        await report("EU CSDDD", "csddd", csddd(false, [{BLOCKED!r}])),
        await report("EU CSDDD", "csddd", csddd(true, [{BLOCKED!r}])),
        await report("TCFD", "tcfd", {{ pillars: [{{ blockers: [{BLOCKED!r}] }}] }}),
      ];""")
    not_ready = ["badge warn", "Article 22 carbon inputs not ready"]
    assert out[0] == {"badge": [not_ready], "notices": [
        ["callout bad", MISSING, [BLOCKED]], ["callout warn", "Something to check", [UNPRICED]]]}
    assert out[1] == {"badge": [["badge ok", "✓ Article 22 carbon inputs ready"]], "notices": [
        ["callout warn", "Ready, with something to check", [BLOCKED, UNPRICED]]]}
    assert out[2] == {"badge": [], "notices": [["callout bad", MISSING, [BLOCKED]]]}


def test_a_year_that_shares_a_day_with_the_one_before_is_no_failed_comparison():
    """31 March years: SECR and ESRS E1 are ready, name no comparative and say why. The page
    knew one reason that is no failure, a first year, and had this one in red."""
    out = drive(REPORT + f"""
      const block = async (reason_code) => {{
        await report("UK SECR", "secr", {{ disclosure_ready: true, blockers: [],
          prior_year_comparative: {{ clause: "SECR", status: "cannot_determine", reason_code,
            reason: {BOTH!r}, blockers: [] }} }});
        const at = root.all((e) => e.localName === "p" && said(e) === {BOTH!r})[0].parentNode;
        return [at.className.trim(), said(at.parentNode.all((e) => e.localName === "h4")[0])];
      }};
      return [await block("prior_period_shares_days"), await block("no_prior_period_on_file"),
              await block("not_comparable"), await block("a_reason_not_known_here")];""")
    assert out == [["callout", "SECR" + "no comparative taken"],
                   ["callout", "SECR" + "first reporting period"],
                   ["callout bad", "SECR" + "cannot determine"],
                   ["callout bad", "SECR" + "cannot determine"]]


def test_a_report_that_warns_of_nothing_shows_nothing():
    out = drive(REPORT + f"""
      return [
        await report("GRI 305", "gri", {{ disclosure_ready: true, blockers: [], warnings: [] }}),
        await report("GRI 305", "gri", {{ disclosure_ready: true, blockers: [], warning: null,
          warnings: ["", " ", null, 3, {{ code: "x" }}], claim_warnings: 2,
          warnings_note: "about them", no_warnings_here: "no", forewarning: "no" }}),
        await report("GRI 305", "gri", {{ disclosure_ready: false, blockers: [{BLOCKED!r}] }}),
      ];""")
    assert [o["notices"] for o in out] == [[], [], [["callout bad", MISSING, [BLOCKED]]]]
    assert [o["badge"] for o in out] == [[READY], [READY], [NOT_READY]]


def test_a_warning_of_the_calculations_is_said_with_them_and_not_twice():
    out = drive(REPORT + """
      const page = await report("GRI 305", "gri", { disclosure_ready: true, blockers: [],
        derivations: { figures: [{ figure: "Total", operation: "blocked", terms: [], reported: 1,
            blocked_reason: "why", reconciles: false }], computed_count: 1, unreconciled: [],
          calculations_refused: ["Total"], warning: "1 figure(s) have NO working shown" } });
      return [page.notices, root.all((e) => e.className === "notice warn").map(said)];""")
    assert out[0] == [] and out[1].count("1 figure(s) have NO working shown") == 1, out


def test_the_footprint_shows_the_summarys_warnings_and_the_coverage_one_once():
    out = drive(REPORT + f"""
      const page = async (summary) => {{
        await open(null); await open("Dashboard");
        await read("/results/summary", {{ run: {{ id: 5, gwp_set: "AR6", created_at: "2026" }},
                                          total_co2e: 1, ...summary }});
        return {{ notices: notices(), times: text().split("2 activities EXCLUDED").length - 1 }};
      }};
      const coverage = {{ coverage_pct: 80, period_scoped: true, warning: "2 activities EXCLUDED" }};
      return [
        await page({{ coverage, removals_not_carried: {LACKS!r},
          scope2: {{ residual_mix: {{ warnings: [{UNPRICED!r}] }}, declared_volume: {{ warnings: [] }} }},
          consolidation: {{ warnings: ["declared without a reason"] }} }}),
        await page({{ coverage }}),
      ];""")
    assert out[0] == {"times": 1, "notices": [["callout warn", "Something to check", [
        LACKS, "declared without a reason", UNPRICED]]]}
    assert out[1] == {"times": 1, "notices": []}


def test_a_call_named_in_a_notice_does_not_widen_the_page():
    """`/removals/carry?from_reporting_period_id=1&reporting_period_id=2` is one word."""
    css = " ".join((SRC / "styles.css").read_text().split())
    rule = css[css.index(" .callout {"):]
    assert "overflow-wrap: break-word;" in rule[:rule.index("}")]


def test_the_page_reads_the_warnings_its_pdf_prints():
    """One rule in two languages: `reasons` (app/services/filed_document.py) reads them for the
    PDF. The page names one key besides, which does not say in its last word what it holds."""
    payload = {
        "warnings": ["a", "b"], "Warning": "c", "claim_warnings": ["d", "a"],
        "double_counting_warning": "e", "blockers": ["f"], "warnings_note": "g",
        "prewarning": "h", "warning_count": "i", "pedigree_method_warning": None,
        "deep": [{"warnings": ["j", ["k"], 4]}, {"x": {"y": {"warning": "l"}}}],
        "early": {"validation_warnings": ["m"]}}
    said = drive(f"return [app.warningsIn({json.dumps(payload)}), "
                 f"app.warningsIn({json.dumps({'removals_not_carried': LACKS})}), "
                 f"app.warningsIn(null)];")
    printed = [text.rsplit(": ", 1)[-1] for text in reasons(payload)[1]]
    assert said == [printed, [LACKS], []] and len(printed) == 8, (said, printed)
