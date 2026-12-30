import { useEffect, useRef, useState } from "react";
import { Access, api, readOnly, ReportingPeriod, runPeriodLabel, Settings } from "../api";
import type { Page } from "../App";
import { ReadOnlyNote } from "./RefusalNotice";
import Warnings from "./Warnings";

const fmt = (v: number | null | undefined, d = 1) =>
  v === null || v === undefined ? "—" : v.toLocaleString(undefined, { maximumFractionDigits: d });

// The sentinel for a deliberate unscoped run. A reporting period is not defaulted,
// because the default was the defect: this client sent no period at all, so every run
// covered the whole uploaded history and a second year's upload doubled the headline.
// The two cases are now both reachable and neither is implicit.
const WHOLE_HISTORY = "whole";

// "frozen", and on what day: of two frozen periods over the same dates the later restates the
// earlier. No day where the period was frozen before the API recorded it.
const frozenOn = (p: ReportingPeriod) =>
  `frozen${p.frozen_at ? ` ${p.frozen_at.slice(0, 10)}` : ""}`;

const periodLabel = (p: ReportingPeriod) =>
  `${p.label}${p.start_date ? ` · ${p.start_date} → ${p.end_date ?? "?"}` : ""}` +
  (p.frozen ? ` · ${frozenOn(p)}` : "");

// For a reader who cannot pick a period: every period, with its dates and whether it is
// frozen or still open, which the picker's labels say only for a writer.
const periodLine = (p: ReportingPeriod) =>
  `${p.label} · ${p.start_date ?? "no start date"} → ${p.end_date ?? "no end date"} · `
  + (p.frozen ? frozenOn(p) : "open");

// A 401 anywhere on this page is App's (it signs out, with the server's reason).
export default function Dashboard({ settings, runId, onSelectRun, claimRun, version,
                                   onChanged, go, access }: {
  settings: Settings; runId?: number; onSelectRun: (id?: number, claim?: number) => void;
  claimRun: () => number; version: number; onChanged: () => void; go: (p: Page) => void;
  access: Access | null;
}) {
  const ro = readOnly(access);
  const [runs, setRuns] = useState<any[]>([]);
  const [summary, setSummary] = useState<any>(null);
  // Why the summary could not be read. Until it is read there is no inventory to show,
  // and none to say is missing: "No emissions inventory yet" is a read's answer.
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const [gwpSet, setGwpSet] = useState("AR6");
  const [busy, setBusy] = useState(false);
  const [seeding, setSeeding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Each read's failure, named and its own: kept in `error`, which only an action clears,
  // a failed read of the runs or periods stood as "service unavailable" after every read
  // had answered.
  const [runsError, setRunsError] = useState<string | null>(null);
  const [periodsError, setPeriodsError] = useState<string | null>(null);
  // Why the latest run is on screen when another was picked: the pick was refused (404).
  // Not kept in `error`, which nothing clears on a later load: this describes what is
  // shown, so picking a run ends it, and it is never shown beside a picked run.
  const [fallback, setFallback] = useState<string | null>(null);
  useEffect(() => { if (runId !== undefined) setFallback(null); }, [runId]);
  const [periods, setPeriods] = useState<ReportingPeriod[]>([]);
  // Whether `periods` was READ: until then an empty list says nothing about the workspace.
  const [periodsRead, setPeriodsRead] = useState(false);
  // "" = nothing chosen yet, which DISABLES the run button. Deliberately not
  // pre-selected: silently choosing for the preparer is how the unscoped run became
  // universal in the first place.
  const [periodChoice, setPeriodChoice] = useState<string>("");
  const [newPeriod, setNewPeriod] = useState<{ label: string; start: string; end: string }
    | null>(null);
  const [creating, setCreating] = useState(false);
  // Every read of the periods takes a number, and only the newest one's answer is kept.
  // The page's first read could answer after the read a new period made, and replaced
  // the list with one that did not have the new period.
  const periodsAsk = useRef(0);
  const takePeriods = (ask: number, items: ReportingPeriod[]) => {
    if (ask !== periodsAsk.current) return;
    setPeriods(items); setPeriodsRead(true);
  };
  // How often the user has changed the period choice: a new period is chosen for them
  // only if they did not choose another while it was being created.
  const choiceMoves = useRef(0);

  // A click whose answer picks a run claims the pick first (App's `claimRun`): a run
  // picked meanwhile, or a later click, wins over this one's answer.
  const loadDemo = async () => {
    setSeeding(true); setError(null);
    const claim = claimRun();
    try { const r = await api.seedDemo(settings); onSelectRun(r.run_id, claim); onChanged(); }
    catch (e: any) { setError(e.message); }
    setSeeding(false);
  };

  // runId and version change while this page is mounted, so an answer for a superseded
  // run (or an older refetch) can land after the current one: it must not replace it.
  // Without the guard, choosing #4 then #5 showed #4's late summary under #5's selector.
  useEffect(() => {
    let live = true;
    setRunsError(null);
    api.runs(settings).then((r) => { if (live) setRuns(r.runs); })
      .catch((e) => { if (live) setRunsError(e.message); });
    // A read that has not answered has not failed: the last read's failure is not its own.
    setSummaryError(null);
    api.summary(settings, runId).then((s) => { if (live) { setSummary(s); setSummaryError(null); } })
      .catch((e) => {
        if (!live) return;
        // The picked run is not this organisation's (a run chosen under another key, say):
        // a 404 now, where it used to be an empty summary shown as "No emissions inventory
        // yet". Drop the pick and show the latest run, saying so.
        if (e?.status === 404 && runId !== undefined) {
          setFallback(`${e.message} — showing the latest run instead.`);
          onSelectRun(undefined);
          return;
        }
        // Not the inventory shown before (another run's, or an older read's).
        setSummary(null); setSummaryError(e.message);
      });
    setPeriodsError(null);
    const ask = ++periodsAsk.current;
    api.reportingPeriods(settings)
      .then((r) => { if (live) takePeriods(ask, r.items); })
      .catch((e) => { if (live && ask === periodsAsk.current) setPeriodsError(e.message); });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, runId, version]);

  const compute = async () => {
    if (!periodChoice) {
      setError("Choose the reporting period this run covers — or “whole history” if you "
               + "deliberately want every uploaded activity in one figure.");
      return;
    }
    setBusy(true); setError(null);
    const claim = claimRun();
    try {
      // undefined for the whole-history case, so no reporting_period_id is sent.
      const r = await api.run(settings, gwpSet,
        periodChoice === WHOLE_HISTORY ? undefined : Number(periodChoice));
      onSelectRun(r.run?.id, claim);
      onChanged();
    } catch (e: any) { setError(e.message); }
    setBusy(false);
  };

  const createPeriod = async () => {
    if (!newPeriod) return;
    const { label, start, end } = newPeriod;
    if (!label.trim() || !start || !end) {
      setError("A reporting period needs a label and both dates — the dates are what "
               + "scope the run, and what every comparative is checked against.");
      return;
    }
    setCreating(true); setError(null);
    const moves = choiceMoves.current;
    try {
      const p = await api.createReportingPeriod(settings, label.trim(), start, end);
      const ask = ++periodsAsk.current;
      takePeriods(ask, (await api.reportingPeriods(settings)).items);
      // The newest read of the periods answered: an older one's failure is not theirs.
      if (ask === periodsAsk.current) setPeriodsError(null);
      // Select what was just created, unless the user chose another period meanwhile.
      if (moves === choiceMoves.current) setPeriodChoice(String(p.id));
      setNewPeriod(null);
    } catch (e: any) { setError(e.message); }
    setCreating(false);
  };

  const cov = summary?.coverage;
  const s2 = summary?.scope2;
  const dq = summary?.data_quality;
  const ms = summary?.method_split;

  return (
    <>
      <div className="panel">
        <div className="row">
          {ro ? (
            <span className="muted">
              Read-only: you can view this workspace's runs and reporting periods; a new
              calculation run or reporting period needs a credential with write access.
            </span>
          ) : (<>
          <label className="muted">Reporting period</label>
          <select value={periodChoice} onChange={(e) => { choiceMoves.current += 1; setPeriodChoice(e.target.value); }}>
            <option value="">— choose —</option>
            {periods.map((p) => (
              <option key={p.id} value={String(p.id)} disabled={p.frozen}>
                {periodLabel(p)}
              </option>
            ))}
            <option value={WHOLE_HISTORY}>Whole history (not a reporting period)</option>
          </select>
          <button onClick={() => setNewPeriod(
            newPeriod ? null : { label: "", start: "", end: "" })}>
            {newPeriod ? "Cancel" : "+ New period"}
          </button>
          <span className="muted">|</span>
          <select value={gwpSet} onChange={(e) => setGwpSet(e.target.value)}>
            <option>AR6</option><option>AR5</option>
          </select>
          <button className="primary" onClick={compute} disabled={busy || !periodChoice}>
            {busy ? "Computing…" : "New calculation run"}
          </button>
          <span className="muted">|</span>
          </>)}
          <label className="muted">Run</label>
          <select value={runId ?? ""} onChange={(e) => onSelectRun(e.target.value ? Number(e.target.value) : undefined)}>
            <option value="">latest</option>
            {runs.map((r) => (
              <option key={r.id} value={r.id}>
                {/* A run with a period is never "whole history", read or not. */}
                #{r.id} · {runPeriodLabel(r, periods)} · {r.gwp_set} ·{" "}
                {r.created_at?.slice(0, 16)} · {fmt(r.total_co2e)} kg
              </option>
            ))}
          </select>
          <span className="muted">runs are immutable — recomputing creates a new one</span>
        </div>
        {ro && periodsRead && (
          <div className="muted" style={{ marginTop: 10 }}>
            {periods.length === 0 ? "No reporting periods have been recorded." : (<>
              Reporting periods:
              <ul style={{ margin: "4px 0 0" }}>
                {periods.map((p) => <li key={p.id}>{periodLine(p)}</li>)}
              </ul>
            </>)}
          </div>
        )}
        {newPeriod && !ro && (
          <div className="row" style={{ alignItems: "flex-end", gap: 10, marginTop: 10 }}>
            <label className="field">Label
              <input style={{ width: 120 }} placeholder="FY2025" value={newPeriod.label}
                     onChange={(e) => setNewPeriod({ ...newPeriod, label: e.target.value })} />
            </label>
            <label className="field">Start
              <input type="date" value={newPeriod.start}
                     onChange={(e) => setNewPeriod({ ...newPeriod, start: e.target.value })} />
            </label>
            <label className="field">End
              <input type="date" value={newPeriod.end}
                     onChange={(e) => setNewPeriod({ ...newPeriod, end: e.target.value })} />
            </label>
            <button className="primary" onClick={createPeriod} disabled={creating}>
              {creating ? "Creating…" : "Create period"}
            </button>
            <span className="muted">
              only activities dated inside the period are computed
            </span>
          </div>
        )}
        {periodChoice === WHOLE_HISTORY && (
          <p className="warn" style={{ marginBottom: 0 }}>
            ⚠ A whole-history run totals <b>every</b> uploaded activity, however many years
            that spans. It is an exploratory view: the annual frameworks (ESRS E1, SECR)
            will refuse to file it, because it would state a multi-year total as the
            period's.
          </p>
        )}
        {fallback && runId === undefined && <p className="warn">⚠ {fallback}</p>}
        {runsError && <p className="bad">Could not read this workspace's runs: {runsError}</p>}
        {periodsError && (
          <p className="bad">Could not read this workspace's reporting periods: {periodsError}</p>
        )}
        {error && <p className="bad">{error}</p>}
      </div>

      {summary?.run ? (
        <>
          {summary.partial && (
            <div className="panel blockers">
              <b className="bad">PARTIAL RUN</b> — excluded: {JSON.stringify(summary.partial_reasons)}
            </div>
          )}
          {/* The payload has carried `coverage.period_scoped` all along; nothing
              displayed it, so an unscoped run was indistinguishable on screen from a
              year's. That silence is half of the defect — the doubled figure was the
              other half. */}
          {cov && cov.period_scoped === false && (
            <div className="panel blockers">
              <b className="bad">NOT SCOPED TO A REPORTING PERIOD</b> — the figures below
              total every uploaded activity, across all years on file. Correct for that
              span, but it is <b>not</b> a reporting period's footprint: on two years of
              data this total is roughly twice the latter year's. Pick a reporting period
              above and recompute before quoting or filing any of it.
            </div>
          )}
          <div className="panel">
            <h2>Run #{summary.run.id} <span className="muted">{summary.run.gwp_set} · {summary.run.created_at}</span></h2>
            <p className="muted" style={{ marginTop: -4 }}>
              {summary.run.reporting_period_id
                ? `Reporting period: ${periods.find((p) => p.id === summary.run.reporting_period_id)
                    ? periodLabel(periods.find((p) => p.id === summary.run.reporting_period_id)!)
                    : `#${summary.run.reporting_period_id}`}`
                : "Reporting period: none — whole uploaded history"}
            </p>
            <div className="kpis">
              <div className="kpi"><div className="v">{fmt(summary.total_co2e)}</div><div className="l">kgCO₂e location-based</div></div>
              <div className="kpi"><div className="v">{fmt(summary.total_co2e_market)}</div><div className="l">kgCO₂e market-based</div></div>
              <div className="kpi"><div className="v">{fmt(summary.biogenic_co2e_separate)}</div><div className="l">biogenic CO₂ (separate)</div></div>
              <div className="kpi">
                <div className="v">{cov?.coverage_pct == null ? "—" : `${cov.coverage_pct}%`}</div>
                <div className="l">coverage ({cov?.coverage_basis})</div>
                <div className="bar"><div style={{ width: `${cov?.coverage_pct || 0}%` }} /></div>
              </div>
              <div className="kpi">
                <div className="v">{dq?.has_data ? dq.emissions_weighted_score : "—"}</div>
                <div className="l">data quality (1 best..5 worst)</div>
              </div>
            </div>
            {/* A null share is a run with nothing to cover, which is not 0% covered. */}
            {cov?.coverage_pct_reason && <p className="warn">⚠ Coverage not measured: {cov.coverage_pct_reason}.</p>}
            {cov?.warning && <p className="warn">⚠ {cov.warning}</p>}
            <Warnings of={summary} shown={[cov?.warning]} />
          </div>

          <div className="panel">
            <h2>By scope <span className="muted">(location basis)</span></h2>
            <div className="scrolls"><table>
              <thead><tr><th>Scope</th><th>kgCO₂e</th><th></th></tr></thead>
              <tbody>
                {(summary.by_scope || []).map((r: any) => (
                  <tr key={r.scope}>
                    <td>Scope {r.scope}</td>
                    <td>{fmt(r.co2e)}</td>
                    <td style={{ width: "50%" }}>
                      <div className="bar"><div style={{ width: `${(100 * r.co2e) / (summary.total_co2e || 1)}%` }} /></div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table></div>
            {s2 && (
              <p className="muted">
                Scope 2 dual: location {fmt(s2.location_based)} / market {fmt(s2.market_based)} kg ·
                contractual {fmt(s2.kwh_contractual)} kWh · grid fallback {fmt(s2.kwh_grid_fallback)} kWh
              </p>
            )}
          </div>

          <div className="panel">
            <h2>Method &amp; uncertainty</h2>
            {ms && (
              <p>
                {Object.entries(ms.co2e_by_method || {}).map(([k, v]: any) => (
                  <span key={k} className="badge" style={{ marginRight: 6 }}>{k}: {fmt(v)} kg</span>
                ))}
                <span className="muted">
                  {ms.primary_data_share_pct == null
                    ? ` · no primary-data or spend-based share: ${ms.share_pct_reason || "not measured"}`
                    : ` · primary-data share ${ms.primary_data_share_pct}% · spend-based ${ms.spend_based_share_pct}%`}
                </span>
              </p>
            )}
            {dq?.has_data && (
              <p className="muted">
                Emissions-weighted 95% band: {fmt(dq.approx_ci95_low)} – {fmt(dq.approx_ci95_high)} kgCO₂e
                · ratings: {Object.entries(dq.co2e_by_rating || {}).map(([k, v]: any) =>
                  <span key={k} className={`badge ${k}`} style={{ marginLeft: 4 }}>{k} {fmt(v)}</span>)}
              </p>
            )}
            {dq?.has_data && ["quantified", "declared_no_measured_variance"].includes(dq.crosswalk?.status) && (
              <p className={dq.crosswalk.status === "quantified" ? "warn" : "muted"}>{dq.crosswalk.statement}</p>
            )}
            {(summary.exclusions || []).length > 0 && (
              <details>
                <summary className="warn">{summary.exclusions.length} excluded activities (click)</summary>
                <div className="scrolls"><table>
                  <tbody>
                    {summary.exclusions.map((x: any, i: number) => (
                      <tr key={i}><td>#{x.activity_id}</td><td className="bad">{x.error}</td></tr>
                    ))}
                  </tbody>
                </table></div>
              </details>
            )}
          </div>
        </>
      ) : summary ? (
        <div className="panel">
          <div className="empty">
            <h3>No emissions inventory yet</h3>
            {ro ? (
              <ReadOnlyNote access={ro} cannot={"Nothing has been calculated in this " +
                "workspace yet, and loading data or calculating needs a credential with " +
                "write access."} />
            ) : (<>
            <p>
              Load the sample dataset to see a complete inventory and reports in one click, or add
              your own activity data and run a calculation.
            </p>
            <div className="cta" style={{ justifyContent: "center" }}>
              <button className="primary big" onClick={loadDemo} disabled={seeding}>
                {seeding ? "Loading…" : "✨ Load demo data"}
              </button>
              <button className="big" onClick={() => go("data")}>Add my own data →</button>
            </div>
            </>)}
          </div>
        </div>
      ) : (
        <div className="panel">
          {summaryError
            ? <p className="bad">Could not read this workspace's inventory: {summaryError}</p>
            : <p className="muted">Reading this workspace's inventory…</p>}
        </div>
      )}
    </>
  );
}
