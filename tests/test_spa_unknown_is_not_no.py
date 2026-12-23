"""The SPA says nothing about the workspace that it has not read.

App kept what a credential's workspace holds as plain booleans and a count, reset to
false and 0. Until /runs and the review queue answered, and for as long after a failed
read as it took the next write to ask again, those resets read as facts:

* Reports told a writer "You don't have a calculation run yet" (and a reader "This
  workspace has no calculation run yet") over a workspace with three runs, and Get started
  offered "Add data" and the sample data to it, "1 of 4 complete".
* Opening a page asked /me again after a failure, but not /runs or the review queue, so
  one transient 503 kept those claims up until something was written.
* "Has data" was inferred from a run or a queued item, so an upload whose every row matched
  a factor, not yet calculated, read as no activity data at all, with both reads answered.
* Footprint's and Reports' run pickers called a run scoped to FY2025 "whole history"
  whenever the periods had not been read, or their read failed.
* The sector card showed an empty, editable profile form when its read of the stored
  profile failed: every field "unanswered", with values stored behind them.
* Get started passed over a step it had not read when it chose the step marked next.
* The sector card called the stored industry missing from a list it had not read.
* Footprint and Audit trail kept a failed read's reason on screen while the next read was
  out, and Audit trail after it had answered.
* The sector card's "unlisted" and "no jurisdiction" saved nothing: api.ts dropped the ""
  the card sends for them.
* The sector card's Check again threw away the lists read from the same server, and a
  failed read of the vocabulary hid the jurisdiction and listing controls unsaid.
* Footprint kept a failed read of its runs or periods as the page's one error, unnamed,
  after every read had answered.
* Audit trail kept its runs' failure on screen while they were asked again.

Each fact is now null until its own read answers, every page gives unknown wording of its
own, a failed read is asked again when a page opens, and a run's period is named from what
was read. These pins read the sources (comments stripped); one runs the run-label rule
under node, one renders Get started for each state of its reads, and one asks the real API
what the activity count says.
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from tests.spa_source_util import calls, definition, flat, joined, source

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _reads_effect():
    effects = [e for e in calls(source("App.tsx"), "useEffect") if "api.runs(" in e]
    assert len(effects) == 1, effects
    return flat(effects[0])


# --- App: what the workspace holds is unknown until read ------------------------------

def test_app_keeps_what_it_has_not_read_unknown():
    app = flat(source("App.tsx"))
    for decl in ("const [hasRun, setHasRun] = useState<boolean | null>(null);",
                 "const [hasData, setHasData] = useState<boolean | null>(null);",
                 "const [reviewCount, setReviewCount] = useState<number | null>(null);"):
        assert decl in app, decl
    # Only a read that said so makes one of them "none".
    assert not re.search(r"setHasRun\(false\)|setHasData\(false\)|setReviewCount\(0\)", app)
    # A new credential's workspace is unknown again, not empty.
    reset = [flat(e) for e in calls(source("App.tsx"), "useEffect") if "setRunId(undefined);" in e]
    assert len(reset) == 1, reset
    for what in ("setHasRun(null);", "setHasData(null);", "setReviewCount(null);",
                 "setReadErrors({});"):
        assert what in reset[0], (what, reset[0])


def test_each_fact_is_read_by_its_own_request_and_a_failure_says_why():
    effect = _reads_effect()
    thens = calls(effect, ".then")
    catches = calls(effect, ".catch")
    assert len(thens) == len(catches) == 3, (thens, catches)
    facts = {"api.runs(settings)": ("setHasRun(r.runs.length > 0);", "runs"),
             "api.activityCount(settings)": ("setHasData(n > 0);", "data"),
             "api.reviewQueue(settings)": ("setReviewCount(q.page.total_matched);", "queue")}
    for (request, (sets, key)), then, catch in zip(facts.items(), thens, catches):
        assert request in effect, request
        assert then.startswith("((") and sets in then, (request, then)
        assert f"setReadErrors((x) => ({{ ...x, {key}: undefined }}));" in then, then
        assert catch == (f"((e) => {{ if (live) setReadErrors((x) => ({{ ...x, {key}: "
                         f"why(e) }})); }})"), catch
    # Has data is the activity count's to say, never inferred from a run or a queued item.
    assert effect.count("setHasData(") == 1, effect
    api = flat(source("api.ts"))
    assert ("activityCount: (s: Settings): Promise<number> => request<ItemsPage>(s, \"GET\", "
            "\"/activities\", { params: { limit: 1 } }).then((p) => p.total_matched),") in api


def test_a_failed_read_is_asked_again_when_a_page_opens():
    app = source("App.tsx")
    assert _reads_effect().endswith("}, [settings.apiKey, settings.baseUrl, version, readAsk])")
    reread = flat(definition(app, "reread"))
    assert reread == "const reread = () => { setReadErrors({}); setReadAsk((n) => n + 1); };"
    open_page = flat(definition(app, "openPage"))
    assert open_page == ("const openPage = (p: Page) => { setPage(p); if (meError) recheck(); "
                         "if (Object.values(readErrors).some(Boolean)) reread(); };"), open_page


# --- the pages: unknown has wording of its own ------------------------------------------

def test_reports_says_no_run_only_after_a_read_said_so():
    reports = flat(source("components/Reports.tsx"))
    assert "hasRun: boolean | null;" in reports
    assert "{!hasRun" not in reports
    assert reports.count("{hasRun === false && readOnly(access) && (") == 1
    assert reports.count("{hasRun === false && !readOnly(access) && (") == 1
    app = flat(source("App.tsx"))
    assert "{hasRun === true && page !== \"home\" && (" in app


def test_get_started_words_an_unread_step_as_unknown():
    home = joined(source("components/Home.tsx"))
    assert "hasData: boolean | null; hasRun: boolean | null; reviewCount: number | null;" in home
    assert "{!hasRun" not in home and "if (!hasRun)" not in home
    # The sample data and the read-only note are for a workspace a read found without a
    # run; the summary is asked for only once one says there is one.
    assert "{hasRun === false && ro && (" in home and "{hasRun === false && !ro && (" in home
    assert "if (hasRun !== true) { setSummary(null); return; }" in home
    steps = flat(definition(source("components/Home.tsx"), "steps"))
    # Unknown is not done, has no action (so it is never the step marked next), and says
    # it is being checked, or why it could not be.
    assert ("{ done: hasData === true, title: \"Add your activity data\", body: hasData === null "
            "? unknown(\"this workspace has activity data\", readErrors.data) :") in steps, steps
    assert "action: hasData === null ? null : ro ? needsWrite :" in steps, steps
    assert ("{ done: hasRun === true, title: \"Calculate your footprint\", body: hasRun === null "
            "? unknown(\"this workspace has a calculation run\", readErrors.runs) :") in steps
    assert "action: hasRun === null ? null : ro ? needsWrite :" in steps, steps
    unknown = joined(definition(source("components/Home.tsx"), "unknown"))
    assert unknown == ("const unknown = (what: string, why?: string) => why ? `Could not check "
                       "whether ${what}: ${why}` : `Checking whether ${what}…`;"), unknown
    # The count does not call an unread step incomplete.
    assert "const unread = steps.filter((s) => !s.done && s.action === null).length;" in home
    assert ("{steps.filter((s) => s.done).length} of {steps.length} complete "
            "{unread > 0 && ` · ${unread} not known yet`}") in home, home
    assert "{reviewCount !== null && reviewCount > 0 && (" in home


def test_the_review_badge_says_when_the_queue_could_not_be_read():
    nav = flat(source("App.tsx"))
    assert ("{it.key === \"review\" && reviewCount !== null && reviewCount > 0 && "
            "( <span className=\"count\">{reviewCount}</span> )}") in nav, nav
    assert ("{it.key === \"review\" && reviewCount === null && readErrors.queue && ( "
            "<span className=\"count\" title={`Could not read the review queue: "
            "${readErrors.queue}`}>?</span> )}") in nav


@pytest.fixture
def env():
    """The real app over one in-memory database holding one factor."""
    from app.models import EmissionFactor
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    seed = session()
    seed.add(EmissionFactor(source="T", version="1", geography="GB", year=2024,
                            category="electricity", subcategory="", unit="kWh",
                            gwp_set="AR6", value=0.2))
    seed.commit()
    seed.close()

    def override():
        s = session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    yield TestClient(main_mod.app, raise_server_exceptions=False)
    main_mod.app.dependency_overrides.clear()


def test_the_activity_count_sees_data_that_has_no_run_and_no_queue(env):
    """The case the inference missed: one row, matched to a factor on upload, never
    calculated. /runs and the review queue are both empty; the activity count is not."""
    client = env
    key = client.post("/organisations", params={"name": "Matched"}).json()["api_key"]
    org = {"X-API-Key": key}
    up = client.post("/activities/upload_csv", headers=org, files={"file": (
        "a.csv", "date,category,subcategory,description,quantity,unit,geo\n"
                 "2025-01-15,electricity,,HQ,1200,kWh,GB\n", "text/csv")})
    assert up.status_code == 200, up.text
    assert up.json()["mapping"]["needs_review"] == 0, up.json()
    runs = client.get("/runs", params={"limit": 100}, headers=org).json()
    queue = client.get("/mappings/review", params={"limit": 100, "offset": 0}, headers=org).json()
    assert runs["runs"] == [] and queue["page"]["total_matched"] == 0
    # What api.activityCount asks, and the number App reads from it.
    count = client.get("/activities", params={"limit": 1}, headers=org)
    assert count.status_code == 200, count.text
    assert count.json()["total_matched"] == 1
    # A reader may ask it too: Get started is shown to every credential.
    user = client.post("/users", json={"email": "aud@m.test", "role": "auditor"}, headers=org)
    tok = client.post("/tokens", params={"scopes": "read", "user_id": user.json()["id"]},
                      json={"label": "aud"}, headers=org).json()["api_key"]
    assert client.get("/activities", params={"limit": 1},
                      headers={"X-API-Key": tok}).json()["total_matched"] == 1


def test_footprint_says_there_is_no_inventory_only_once_a_read_said_so():
    """Footprint's empty state was the else of `summary?.run`: "No emissions inventory
    yet", and the sample data offered, over a workspace with runs while its summary was
    unanswered, and again after the read failed (reproduced: held, then a 503)."""
    dash = flat(source("components/Dashboard.tsx"))
    shown = dash.find("{summary?.run ? (")
    empty = dash.find(") : summary ? ( <div className=\"panel\"> <div className=\"empty\"> "
                      "<h3>No emissions inventory yet</h3>")
    unread = dash.find(") : ( <div className=\"panel\"> {summaryError ? <p className=\"bad\">"
                       "Could not read this workspace's inventory: {summaryError}</p> : <p "
                       "className=\"muted\">Reading this workspace's inventory…</p>} </div> )}")
    assert -1 < shown < empty < unread, (shown, empty, unread)
    assert dash.count("No emissions inventory yet") == 1
    effect = [flat(e) for e in calls(source("components/Dashboard.tsx"), "useEffect")
              if "api.summary(" in e]
    assert len(effect) == 1, effect
    assert "if (live) { setSummary(s); setSummaryError(null); }" in effect[0], effect[0]
    # A failed read clears the inventory shown before it: another run's, or a stale one.
    assert "setSummary(null); setSummaryError(e.message);" in effect[0], effect[0]


def test_a_new_read_of_the_inventory_is_not_shown_the_last_ones_failure():
    """After the latest run's summary failed (a 503), picking run #3 kept "Could not read
    this workspace's inventory: service unavailable" on screen for as long as #3's read was
    out (reproduced, held): that failure was the previous read's. A read that has not
    answered has not failed, so each one starts without the last one's reason, and the page
    says it is reading."""
    effect = [flat(e) for e in calls(source("components/Dashboard.tsx"), "useEffect")
              if "api.summary(" in e]
    assert len(effect) == 1, effect
    assert "setSummaryError(null); api.summary(settings, runId)" in effect[0], effect[0]


def test_footprint_names_the_read_that_failed_and_drops_it_when_it_asks_again():
    """Footprint put a failed read of the runs or of the reporting periods in the page's
    one `error`, which only an action clears: "service unavailable", with nothing to say
    what had not been read, stood over the page after every read had answered (reproduced:
    three 503s, three held re-reads, three answers). Each read has a failure of its own,
    named, cleared when it is asked again, the periods' also when a newer read answers."""
    src = source("components/Dashboard.tsx")
    effect = [flat(e) for e in calls(src, "useEffect") if "api.runs(" in e]
    assert len(effect) == 1, effect
    runs = effect[0].find("setRunsError(null); api.runs(settings)")
    periods = effect[0].find("setPeriodsError(null); const ask = ++periodsAsk.current; "
                             "api.reportingPeriods(settings)")
    assert -1 < runs and -1 < periods, effect[0]
    assert calls(effect[0][runs:], ".catch")[0] == (
        "((e) => { if (live) setRunsError(e.message); })"), effect[0]
    assert calls(effect[0][periods:], ".catch")[0] == (
        "((e) => { if (live && ask === periodsAsk.current) setPeriodsError(e.message); })")
    assert "setError(" not in effect[0], effect[0]
    assert ("takePeriods(ask, (await api.reportingPeriods(settings)).items); if (ask === "
            "periodsAsk.current) setPeriodsError(null);") in flat(definition(src, "createPeriod"))
    page = flat(src)
    for shown in ("{runsError && <p className=\"bad\">Could not read this workspace's runs: "
                  "{runsError}</p>}",
                  "{periodsError && ( <p className=\"bad\">Could not read this workspace's "
                  "reporting periods: {periodsError}</p> )}"):
        assert shown in page, shown


def test_the_audit_trail_says_a_read_failed_only_of_the_read_that_did():
    """Audit trail kept one error for both of its reads and never cleared it. After run
    #4's lineage read failed (a 503), picking #3 showed "service unavailable" above #3's
    lineage once that had been read, and picking #2 with its read failing left #3's lineage
    under the #2 selector (reproduced). Each read has a failure of its own, cleared when it
    answers or is asked again, and a failed lineage read drops the lineage shown before."""
    src = source("components/Lineage.tsx")
    effects = [flat(e) for e in calls(src, "useEffect")]
    runs = [e for e in effects if "api.runs(" in e]
    lineage = [e for e in effects if "api.lineage(" in e]
    assert len(runs) == len(lineage) == 1, effects
    # Asked again (a write elsewhere bumps `version`), the runs' last failure is not the
    # new read's: it stayed up while that read was out (reproduced, held).
    assert "setRunsError(null); api.runs(settings)" in runs[0], runs[0]
    assert "if (!live) return; setRunsError(null);" in calls(runs[0], ".then")[0], runs[0]
    assert calls(runs[0], ".catch")[0] == "((e) => { if (live) setRunsError(e.message); })"
    assert "setLineageError(null); api.lineage(settings, selected)" in lineage[0], lineage[0]
    assert calls(lineage[0], ".catch")[0] == ("((e) => { if (live) { setData(null); "
                                              "setLineageError(e.message); } })"), lineage[0]
    page = flat(src)
    assert "setError(" not in page and "{error &&" not in page
    assert ("{runsError && <p className=\"bad\">Could not read this workspace's runs: "
            "{runsError}</p>}") in page
    assert ("{lineageError && <p className=\"bad\">Could not read the lineage of run "
            "#{selected}: {lineageError}</p>}") in page


# --- Get started: the step marked next --------------------------------------------------

def _node(script, plan, needs):
    node = shutil.which("node")
    if not (node and all((ROOT / "frontend" / "node_modules" / n).exists() for n in needs)):
        why = "needs node, and the SPA's toolchain installed (npm ci in frontend/)"
        if os.environ.get("CI"):
            pytest.fail(f"{why}: a skipped pin is no pin")
        pytest.skip(why)
    done = subprocess.run([node, str(ROOT / "tests" / script), json.dumps(plan)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout)


def _render(component, renders):
    """The component's first render for each set of props, as HTML (tests/spa_render.mjs)."""
    return _node("spa_render.mjs", {"component": component, "renders": renders},
                 ["esbuild", "react", "react-dom"])


class _Steps(HTMLParser):
    """Get started's checklist as rendered: each step's state ("done", "next" or "") and
    its text, the action it offers included."""

    def __init__(self, html):
        super().__init__()
        self.steps, self._open = [], 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if self._open:
            self._open += tag == "div"
        elif tag == "div" and (dict(attrs).get("class") or "").split()[:1] == ["check"]:
            self.steps.append({"state": dict(attrs)["class"][len("check"):].strip(), "text": ""})
            self._open = 1

    def handle_endtag(self, tag):
        if self._open and tag == "div":
            self._open -= 1

    def handle_data(self, data):
        if self._open:
            self.steps[-1]["text"] += data


_HOME = {"settings": {"baseUrl": "http://api.test", "apiKey": "key"}, "version": 0,
         "go": "<fn>", "onChanged": "<fn>", "onSelectRun": "<fn>", "claimRun": "<fn>",
         "reviewCount": None, "readErrors": {}, "meError": None}
_READER = {"mayWrite": False, "mayAdminister": False, "kind": "token", "tokenId": 1,
           "role": "auditor", "scopes": "read", "actor": "user:aud@x.test"}


def test_get_started_marks_no_step_next_past_one_it_has_not_read():
    """'Next' was the first step not done that offered an action, and a step whose read had
    not answered offers none, so it was passed over. With the activity count and /runs
    unanswered (or failing), Get started marked "Generate a disclosure" next over a
    workspace with no data and no run, and with only the count unread it sent an empty
    workspace to "Go to footprint" (reproduced in jsdom, reads held or at 503). A step not
    read may be the next one: the step marked next is the first one not done, once a read
    says it is not done. Step 1 is a fact, never next and never in the way. Rendered from
    the real component, once per state."""
    cases = [  # (reached, hasData, hasRun, access): the step marked next, the count line
        ((True, None, None, None), (None, "1 of 4 complete · 2 not known yet")),
        ((True, True, None, None), (None, "2 of 4 complete · 1 not known yet")),
        ((True, None, False, None), (None, "1 of 4 complete · 1 not known yet")),
        ((True, None, True, None), (None, "2 of 4 complete · 1 not known yet")),
        ((False, None, None, None), (None, "0 of 4 complete · 3 not known yet")),
        ((True, None, None, _READER), (None, "1 of 4 complete · 2 not known yet")),
        # Known: the first step not done is next, and only it offers what to do.
        ((True, False, None, None), (2, "1 of 4 complete · 1 not known yet")),
        ((True, False, False, None), (2, "1 of 4 complete")),
        ((True, False, True, None), (2, "2 of 4 complete")),
        ((True, True, False, None), (3, "2 of 4 complete")),
        ((True, True, True, None), (4, "3 of 4 complete")),
        ((True, False, False, _READER), (2, "1 of 4 complete")),
        # Step 1 unknown does not hide the step there is something to do about.
        ((False, False, None, None), (2, "0 of 4 complete · 2 not known yet")),
    ]
    pages = _render("components/Home", [
        {**_HOME, "reached": r, "hasData": d, "hasRun": n, "access": a}
        for (r, d, n, a), _ in cases])
    assert len(pages) == len(cases)
    for ((r, d, n, a), (nxt, count)), page in zip(cases, pages):
        state = (r, d, n, "reader" if a else "writer")
        steps = _Steps(page).steps
        assert len(steps) == 4, (state, page)
        assert steps[0]["text"].startswith(("✓" if r else "1") + "Create your workspace"), steps
        marked = [i + 1 for i, s in enumerate(steps) if s["state"] == "next"]
        assert marked == ([nxt] if nxt else []), (state, [s["state"] for s in steps])
        offers = [i + 1 for i, s in enumerate(steps)
                  if "→" in s["text"] or "Needs a credential with write access" in s["text"]]
        assert offers == marked, (state, offers)
        said = re.search(r"<h2>Your setup</h2><div class=\"spacer\"></div>"
                         r"<span class=\"muted\">([^<]*)</span>", page)
        assert said and said.group(1) == count, (state, said and said.group(1))


# --- a run's period is named from what was read -----------------------------------------

def _call(module, fn, args):
    return _node("spa_call.mjs", {"module": module, "fn": fn, "calls": args}, ["typescript"])


def test_a_run_with_a_period_is_never_called_whole_history():
    # Neither run picker says "whole history" of a run by itself any more: both fell back
    # to it for every run whose period they had not read. They name it by one rule.
    dash = flat(source("components/Dashboard.tsx"))
    reports = flat(source("components/Reports.tsx"))
    assert '"whole history"' not in dash and '"whole history"' not in reports
    assert "· {runPeriodLabel(r, periods)} ·" in dash, dash
    assert "`#${r.id} · ${runPeriodLabel(r, periods, true)} · ${r.gwp_set} · " in reports
    # The rule, run: only a run with NO period is whole history.
    fy = {"id": 1, "label": "FY2025", "start_date": "2025-01-01", "end_date": "2025-12-31",
          "frozen": False}
    scoped, unscoped, unstated = {"reporting_period_id": 1}, {"reporting_period_id": None}, {}
    said = _call("api", "runPeriodLabel", [
        [scoped, [fy]], [scoped, [fy], True], [scoped, []], [scoped, [], True],
        [scoped, [{**fy, "id": 2}]], [unscoped, []], [unscoped, [fy], True], [unstated, [fy]],
    ])
    assert said == ["FY2025", "FY2025 (2025-01-01 → 2025-12-31)",
                    "reporting period #1", "reporting period #1", "reporting period #1",
                    "whole history", "whole history", "reporting period not stated"], said


# --- the sector card: the stored profile, or no form -----------------------------------

def test_the_sector_card_shows_the_profile_only_once_it_is_read():
    card = flat(source("components/SectorCard.tsx"))
    # The form is the stored profile, so it is shown only once that was read: until then,
    # and after a failed read, there is no form to read as "unanswered" or to save over
    # the stored values, and the card says why.
    assert "{profileRead && ( <fieldset disabled={!!ro} style=" in card
    assert ("{!ro && profileRead && ( <div className=\"row\" style={{ marginTop: 16 }}> "
            "<button className=\"primary\" onClick={save} disabled={busy}>") in card
    assert card.count("<fieldset") == 1 and card.count("onClick={save}") == 1
    status = card.find("{!profileRead && (")
    assert -1 < status < card.find("<fieldset"), "the card does not say why there is no form"
    said = card[status:card.find("<fieldset")]
    assert ("Could not read the stored profile, so it is not shown and cannot be changed "
            "here: {profileError}{\" \"} <button onClick={() => setProfileAsk((n) => n + 1)}>"
            "Check again</button>") in said, said
    assert "Reading the stored profile…" in said
    # Every field is set from the answer, an absent value included: a field left as it was
    # would show the previous endpoint's value as this one's.
    effect = [flat(e) for e in calls(source("components/SectorCard.tsx"), "useEffect")
              if "api.applicability(" in e]
    assert len(effect) == 1 and effect[0].endswith(
        "}, [settings.baseUrl, settings.apiKey, profileAsk])"), effect
    read = calls(effect[0], ".then")[-1]
    for line in ("setChosen(p.sector ?? \"\");",
                 "setEmp(p.employees != null ? String(p.employees) : \"\");",
                 "setTurn(p.annual_turnover != null ? String(p.annual_turnover) : \"\");",
                 "setBs(p.balance_sheet_total != null ? String(p.balance_sheet_total) : \"\");",
                 "setCur(p.currency ?? \"EUR\");",
                 "setJur(p.jurisdictions ?? []); setTouchedJur(p.jurisdictions != null);",
                 "setMkt(p.listed_markets ?? []); setTouchedMkt(p.listed_markets != null);",
                 "setProfileRead(true);"):
        assert line in read, (line, read)
    assert "if (p." not in read, read
    failed = calls(effect[0], ".catch")[-1]
    assert failed == "((e) => { if (live) setProfileError(String(e.message || e)); })", failed


def test_the_industry_shown_is_the_stored_one_even_when_the_list_is_unread():
    """With the sector catalogue unreadable (a 503), the Industry select showed "Select
    your industry…", the unanswered placeholder, over a stored sector: a controlled select
    whose value matches no option shows its first. The stored key is now an option of its
    own whenever the list read from the server does not hold it."""
    card = flat(source("components/SectorCard.tsx"))
    unlisted = ("{chosen && !cat?.sectors.some((s) => s.key === chosen) && ( <option "
                "value={chosen}>")
    at = card.find(unlisted)
    assert -1 < card.find("<option value=\"\">Select your industry…</option>") < at, card[:0]
    assert at < card.find("{(cat?.sectors || []).map((s) => (")


def test_the_stored_industry_is_called_missing_from_the_list_only_once_one_was_read():
    """The stored industry's own option said it was "not in the industry list read from
    the server" while no list had been read: with /sectors slow, the stored manufacturing,
    which the list holds, was called missing from it until the list arrived, and with
    /sectors at 503 the claim stood beside the error (reproduced). It is made only of a
    list that was read; until one is, the option says so. A list read for the base URL (or
    key) left behind is not the one in use either: it goes with that URL's profile."""
    card = flat(source("components/SectorCard.tsx"))
    option = ("<option value={chosen}> {chosen} ({cat ? \"not in the industry list read "
              "from the server\" : \"the industry list has not been read\"}) </option>")
    assert card.count(option) == 1, card
    assert card.count("not in the industry list") == 1
    effects = [flat(e) for e in calls(source("components/SectorCard.tsx"), "useEffect")]
    reset = "(() => { setCat(null); setVocab(null); }, [settings.baseUrl, settings.apiKey])"
    read = [e for e in effects if "api.sectors(" in e]
    assert reset in effects and len(read) == 1, effects
    assert effects.index(reset) < effects.index(read[0]), effects


def test_the_sector_card_keeps_the_lists_it_read_when_it_asks_again():
    """Check again threw away the industry, jurisdiction and market lists already read
    from the same server: with their re-read failing, the stored industry was said to come
    from a list "not read", and the jurisdiction and listing controls went without a word,
    as the vocabulary read's failure was swallowed (reproduced). The lists go with the
    server they were read from, so only a new base URL or key drops them, and a failed read
    of the vocabulary says so where its controls would be."""
    src = source("components/SectorCard.tsx")
    effects = [flat(e) for e in calls(src, "useEffect")]
    reset = [e for e in effects if "setCat(null)" in e or "setVocab(null)" in e]
    assert reset == ["(() => { setCat(null); setVocab(null); }, "
                     "[settings.baseUrl, settings.apiKey])"], reset
    read = [e for e in effects if "api.sectors(" in e]
    assert len(read) == 1 and effects.index(reset[0]) < effects.index(read[0]), effects
    vocab = read[0].find("api.applicabilityVocab(")
    assert -1 < read[0].find("setVocabError(null);") < vocab, read[0]
    assert calls(read[0][vocab:], ".catch")[0] == (
        "((e) => { if (live) setVocabError(String(e.message || e)); })"), read[0]
    card = flat(src)
    said = ("{!vocab && vocabError && ( <div className=\"notice warn\" style={{ marginTop: 14 "
            "}}> Could not read the lists of jurisdictions and listing markets, so where you "
            "operate and whether you are listed cannot be shown or changed here: {vocabError} "
            "</div> )}")
    assert -1 < card.find("<fieldset") < card.find(said) < card.find("</fieldset>"), card


def test_the_sector_card_records_unlisted_and_no_jurisdiction(env):
    """The card says to record "unlisted" by clicking a market and clicking it again, and
    its save then sends `listed_markets` as "": how the API records "answered: none". The
    same for a jurisdiction clicked off. api.ts dropped every "" from a query string, so
    the save sent `employees=50` alone and both stayed unanswered (reproduced in the card).
    What the card's save passes to api.setProfile, sent by api.ts, replayed on the app."""
    client = env
    key = client.post("/organisations", params={"name": "Unlisted"}).json()["api_key"]
    org = {"X-API-Key": key}
    before = client.get("/applicability", headers=org).json()["entity_profile"]
    assert (before.get("jurisdictions"), before.get("listed_markets")) == (None, None), before
    card = flat(source("components/SectorCard.tsx"))
    for line in ("if (touchedJur) p.jurisdictions = jur.join(\",\");",
                 "if (touchedMkt) p.listed_markets = mkt.join(\",\");"):
        assert line in card, line
    out = _node("spa_call.mjs", {"module": "api", "fn": "api.setProfile", "record": True,
                                 "calls": [[{"baseUrl": "http://testserver", "apiKey": key},
                                            {"employees": 50, "jurisdictions": "",
                                             "listed_markets": ""}]]}, ["typescript"])
    req, = out["sent"]
    saved = client.request(req["method"], req["url"], headers=req["headers"])
    assert saved.status_code == 200, saved.text
    after = client.get("/applicability", headers=org).json()["entity_profile"]
    assert (after.get("employees"), after.get("jurisdictions"),
            after.get("listed_markets")) == (50, [], []), (req["url"], after)
