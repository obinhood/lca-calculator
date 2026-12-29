"""A late answer never overwrites a newer one: the SPA's click handlers.

PR #153 guarded the effects and App's callbacks; a handler that awaits a write and then
sets something could still be overtaken by a later answer, or answer over a newer choice.
Each of these was reproduced in a jsdom harness on the bundled SPA (one request held so
that its answer arrived late):

* Footprint's "New calculation run": the user picked run #3 while it ran; its answer
  moved the picker to #4. Of two calculations (with a visit to another page between, which
  remounts the page and re-enables the button) the OLDER one, answering last, set the run.
* Footprint's "Create period": the page's first read of the periods answered after the
  one the create made, and the new period vanished from the list; and a period picked
  while the create was out was replaced by the new one.
* The sector card's save answered under a base URL edited meanwhile, and said "Saved"
  there; a save made before the card had read the stored profile was overwritten on
  screen by the late read (the field showed 100, with 12 stored).
* Review: two decisions out at once, the second refused first: the first's refusal then
  replaced the second's, which was lost.
* Activity data's "Load sample data" opened Footprint when it answered, after the user
  had gone to Settings.
* Reports: a PDF or CSV was built from the inputs as they were at the click, not from the
  report on screen: edit a denominator after generating, and the CSV carried the new one.

The Reports runner's own "Generate report" did not reproduce: the button is disabled
while a report is out, and a second click sent nothing. These pins read the sources,
comments stripped.
"""
import re

from tests.spa_source_util import calls, definition, flat, source


# --- the run the pages show: a click claims it, a later claim or pick supersedes it ----

def test_a_run_picked_by_a_late_answer_never_replaces_a_newer_pick():
    app = source("App.tsx")
    assert "const selectRun = scoped(pickRun);" in app, "a pick is set as it answers"
    claim = flat(definition(app, "claimRun"))
    assert claim == "const claimRun = () => ++runPicks.current;", claim
    pick = flat(definition(app, "pickRun"))
    assert pick == ("const pickRun = (id?: number, claim?: number) => { if (claim === "
                    "undefined) runPicks.current += 1; else if (claim !== runPicks.current) "
                    "return; setRunId(id); };"), pick
    assert "const runPicks = useRef(0);" in app
    # setRunId is pickRun's, and the credential reset's: nothing else sets the run.
    assert flat(app).count("setRunId(") == 2, flat(app).count("setRunId(")
    page = flat(app)
    for el in ("<Home ", "<Dashboard "):
        at = page.index(el)
        tag = page[at:page.index("/>", at)]
        assert "onSelectRun={selectRun}" in tag and "claimRun={claimRun}" in tag, tag


def _claims_then_picks(component, handler, answer):
    body = flat(definition(source(component), handler))
    claimed = body.find("const claim = claimRun();")
    awaited = body.find("await api.")
    picked = body.find(f"onSelectRun({answer}, claim);")
    assert -1 < claimed < awaited < picked, (component, handler, body)
    assert body.count("onSelectRun(") == 1, body


def test_each_click_that_picks_a_run_claims_it_before_it_asks():
    _claims_then_picks("components/Dashboard.tsx", "compute", "r.run?.id")
    _claims_then_picks("components/Dashboard.tsx", "loadDemo", "r.run_id")
    _claims_then_picks("components/Home.tsx", "loadDemo", "r.run_id")
    for c in ("components/Dashboard.tsx", "components/Home.tsx"):
        assert "onSelectRun: (id?: number, claim?: number) => void;" in flat(source(c)), c
        assert "claimRun: () => number;" in flat(source(c)), c


# --- Footprint's reporting periods -------------------------------------------------------

def test_the_newest_read_of_the_periods_is_the_one_kept():
    dash = source("components/Dashboard.tsx")
    assert "const periodsAsk = useRef(0);" in dash, "every read of the periods is kept"
    take = flat(definition(dash, "takePeriods"))
    assert take == ("const takePeriods = (ask: number, items: ReportingPeriod[]) => { if (ask "
                    "!== periodsAsk.current) return; setPeriods(items); setPeriodsRead(true); };"), take
    # The only place the list is set, and both reads go through it, each with the number
    # it took before it asked.
    assert flat(dash).count("setPeriods(") == 1
    effect = [flat(e) for e in calls(dash, "useEffect") if "api.reportingPeriods(" in e]
    assert len(effect) == 1, effect
    assert ("const ask = ++periodsAsk.current; api.reportingPeriods(settings) .then((r) => { "
            "if (live) takePeriods(ask, r.items); })") in effect[0], effect[0]
    create = flat(definition(dash, "createPeriod"))
    asked = create.find("const ask = ++periodsAsk.current;")
    assert -1 < create.find("await api.createReportingPeriod(") < asked < create.find(
        "takePeriods(ask, (await api.reportingPeriods(settings)).items);"), create


def test_a_new_period_is_not_chosen_over_a_choice_made_while_it_was_created():
    dash = flat(source("components/Dashboard.tsx"))
    assert "const choiceMoves = useRef(0);" in dash
    assert ("<select value={periodChoice} onChange={(e) => { choiceMoves.current += 1; "
            "setPeriodChoice(e.target.value); }}>") in dash
    assert dash.count("setPeriodChoice(") == 2, dash.count("setPeriodChoice(")
    create = flat(definition(source("components/Dashboard.tsx"), "createPeriod"))
    moves = create.find("const moves = choiceMoves.current;")
    assert -1 < moves < create.find("await api.createReportingPeriod("), create
    assert "if (moves === choiceMoves.current) setPeriodChoice(String(p.id));" in create


# --- the sector card's save ---------------------------------------------------------------

def test_a_save_that_answers_for_a_credential_left_behind_says_nothing():
    card = source("components/SectorCard.tsx")
    save = flat(definition(card, "save"))
    assert save.startswith("const save = async () => { const mine = ++saveAsk.current;"), save
    after = save[save.find("await api.setProfile("):]
    assert -1 < after.find("if (mine !== saveAsk.current) return;") < after.find("setSaved("), after
    assert "if (mine === saveAsk.current) setErr(String(e.message || e));" in save, save
    assert "finally { if (mine === saveAsk.current) setBusy(false); }" in save, save
    # A new credential (or URL) retires the save that is out, and starts the card afresh.
    effect = [flat(e) for e in calls(card, "useEffect") if "api.applicability(" in e]
    assert len(effect) == 1, effect
    assert effect[0].startswith("(() => { let live = true; saveAsk.current += 1; "
                                "setSaved(null); setErr(null); setBusy(false); "
                                "setProfileRead(false); setProfileError(null);"), effect[0]


# --- Review: one decision at a time -------------------------------------------------------

def test_review_takes_one_decision_at_a_time():
    review = flat(source("components/Review.tsx"))
    act = flat(definition(source("components/Review.tsx"), "act"))
    assert act == ("const act = async (activity: any, fn: () => Promise<MappingDecision>) => { "
                   "if (acting.current) return; "
                   "acting.current = true; setActing(true); setError(null); try { "
                   "const { warnings } = await fn(); "
                   "setWarned(warnings.length > 0 ? { activity, warnings } : null); "
                   "if (warnings.length > 0) scrollUp(); refresh(); onChanged(); } "
                   "catch (e: any) { setError(`Activity #${activity.activity_id}: ${e.message}`); } "
                   "finally { acting.current = false; setActing(false); } };"), act
    assert "const [isActing, setActing] = useState(false);" in review
    assert "const acting = useRef(false);" in review
    # While one is out, no other can be started from the page.
    assert "<button className=\"primary\" disabled={isActing || !sf}" in review
    assert "<button disabled={isActing || !overrideSel[q.activity_id]}" in review
    assert review.count("act(q, () =>") == 2


# --- Activity data's sample data: it opens Footprint only if the user is still here ------

def test_the_sample_data_does_not_move_a_user_who_has_left_the_page():
    upload = source("components/Upload.tsx")
    assert ("useEffect(() => { shown.current = true; return () => { shown.current = false; }; "
            "}, []);") in flat(upload)
    demo = flat(definition(upload, "loadDemo"))
    assert "await api.seedDemo(settings); onChanged(); if (shown.current) go(\"footprint\");" in demo
    assert len(re.findall(r"\bgo\(\"footprint\"\)", demo)) == 1, demo


# --- Reports: a download is the report on screen ----------------------------------------

def test_a_download_exports_the_report_on_screen_not_the_inputs_now():
    reports = source("components/Reports.tsx")
    download = flat(definition(reports, "downloadServer"))
    assert "reportRequests(" not in download, download
    assert download.startswith("const downloadServer = async (format: \"csv\" | \"pdf\") => "
                               "{ if (!shownRq) return;"), download
    assert ("await api.exportReport(settings, fw.key, { format, ...shownRq.export }, "
            "shownRq.json);") in download, download
    generate = flat(definition(reports, "generate"))
    assert generate.startswith("const generate = async () => { setError(null); "
                               "setReport(null); setShownRq(null);"), generate
    assert ("const rq = reportRequests(fw, vals, runId, assessmentId); setReport(await "
            "api.report(settings, rq.path, rq.report, rq.json)); setShownRq(rq);") in generate
    # One request per report: the one generate makes, which the downloads then reuse.
    assert flat(reports).count("reportRequests(") == 1
    assert flat(reports).count("setShownRq(") == 2
