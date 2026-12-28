import { useEffect, useState } from "react";
import { Access, api, readOnly, Settings } from "../api";
import type { Page, ReadErrors } from "../App";
import { ReadOnlyNote } from "./RefusalNotice";

const fmt = (v: number | null | undefined, d = 1) =>
  v === null || v === undefined ? "—" : v.toLocaleString(undefined, { maximumFractionDigits: d });

// A step whose read has not answered: it is being checked, or the read failed and says why.
const unknown = (what: string, why?: string) =>
  why ? `Could not check whether ${what}: ${why}` : `Checking whether ${what}…`;

// The guided landing INSIDE the app: a 4-step checklist that always says what to do next,
// plus a snapshot once there is a footprint. `hasData`, `hasRun` and `reviewCount` are
// App's reads: null until each answers, and while it has failed (`readErrors` says why).
export default function Home({ settings, go, version, hasData, hasRun, reviewCount,
                              readErrors, onChanged, onSelectRun, claimRun, reached, access,
                              meError }: {
  settings: Settings; go: (p: Page) => void; version: number;
  hasData: boolean | null; hasRun: boolean | null; reviewCount: number | null;
  readErrors: ReadErrors; onChanged: () => void;
  onSelectRun: (id?: number, claim?: number) => void; claimRun: () => number;
  reached: boolean; access: Access | null; meError: string | null;
}) {
  const ro = readOnly(access);
  const [summary, setSummary] = useState<any>(null);
  const [seeding, setSeeding] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (hasRun !== true) { setSummary(null); return; }
    // `version` moves after every write, so an older ask can answer after a newer one.
    let live = true;
    api.summary(settings).then((s) => { if (live) setSummary(s); }).catch(() => {});
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, version, hasRun]);

  // A 401 is App's (it signs out, with the server's reason); anything else is shown here.
  // The sample data's run is picked when it answers, unless the user picked another since
  // (App's `claimRun`).
  const loadDemo = async () => {
    setSeeding(true); setError(null);
    const claim = claimRun();
    try { const r = await api.seedDemo(settings); onSelectRun(r.run_id, claim); onChanged(); }
    catch (e: any) { setError(e.message); }
    setSeeding(false);
  };

  // A read-only credential can see where setup stands but cannot do the next step, so
  // the steps that WRITE say so instead of offering a button that would be refused.
  const needsWrite = <span className="muted">Needs a credential with write access</span>;
  // step state: done | next (the first step not done, once that is known) | todo
  // Step 1 is a fact, not a task: nothing here creates a workspace. It is done, and says
  // the credential is active, once a read made with it has answered (`reached`). Before
  // that it is unknown, not undone: a /me that failed or has not answered yet is not a
  // missing workspace, so step 1 is never the one marked next, and never hides the step
  // there is something to do about. Steps 2 and 3 are the same: until App's read of the
  // activity count (or /runs) answers they are unknown, with no action, so an unread
  // workspace is never told to add the data or the run it may already have.
  const steps = [
    { done: reached, title: "Create your workspace",
      body: reached ? "Your organisation is set up and this credential is active."
        : meError ? `Could not confirm this credential with the server: ${meError}`
        : "Checking this credential with the server…", action: null as any },
    { done: hasData === true, title: "Add your activity data",
      body: hasData === null ? unknown("this workspace has activity data", readErrors.data)
        : "Upload a CSV of energy, travel, fuel and waste — or load our sample dataset.",
      action: hasData === null ? null : ro ? needsWrite
        : <button className="primary" onClick={() => go("data")}>Add data →</button> },
    { done: hasRun === true, title: "Calculate your footprint",
      body: hasRun === null ? unknown("this workspace has a calculation run", readErrors.runs)
        : "We match every line to an emission factor and produce an immutable run.",
      action: hasRun === null ? null : ro ? needsWrite
        : <button className="primary" onClick={() => go("footprint")}>Go to footprint →</button> },
    { done: false, title: "Generate a disclosure",
      body: "Pick a framework — SECR, CSRD, ISSB, CDP and 23 more — and generate the report.",
      action: <button className="primary" onClick={() => go("reports")}>Browse reports →</button> },
  ];
  // Next is the first task (step 2 on) not done, and only once a read says it is not done
  // (an unread step has no action). An unread step may be the next one, so no later step
  // is marked in its place: passing over it marked "Generate a disclosure" next while the
  // activity count and /runs were unanswered, over a workspace with no data and no run.
  const first = steps.findIndex((s, i) => i > 0 && !s.done);
  const nextIdx = first !== -1 && steps[first].action !== null ? first : -1;
  // Steps not known to be done or not: an unknown step is not an incomplete one.
  const unread = steps.filter((s) => !s.done && s.action === null).length;

  return (
    <>
      {hasRun === false && ro && (
        <ReadOnlyNote access={ro} cannot={"You can see this workspace's setup and anything " +
          "it has calculated, but loading data and calculating need a credential with " +
          "write access."} />
      )}
      {hasRun === false && !ro && (
        <div className="card" style={{ background: "var(--brand-soft)", borderColor: "transparent" }}>
          <div className="row" style={{ justifyContent: "space-between" }}>
            <div>
              <h2>Not sure where to start?</h2>
              <p className="lead" style={{ margin: "4px 0 0", color: "var(--brand-ink)" }}>
                Load a sample company's data and get a complete footprint and reports in one click.
                You can clear it and add your own data later.
              </p>
            </div>
            <button className="primary big" onClick={loadDemo} disabled={seeding}>
              {seeding ? "Loading…" : "✨ Load sample data"}
            </button>
          </div>
          {error && <p className="bad" style={{ marginBottom: 0 }}>{error}</p>}
        </div>
      )}

      <div className="card">
        <div className="card-head">
          <h2>Your setup</h2>
          <div className="spacer" />
          <span className="muted">
            {steps.filter((s) => s.done).length} of {steps.length} complete
            {unread > 0 && ` · ${unread} not known yet`}
          </span>
        </div>
        <div className="checklist">
          {steps.map((s, i) => (
            <div key={s.title}
                 className={"check " + (s.done ? "done" : i === nextIdx ? "next" : "")}>
              <div className="n">{s.done ? "✓" : i + 1}</div>
              <div className="body">
                <b>{s.title}</b>
                <span>{s.body}</span>
              </div>
              {!s.done && i === nextIdx && s.action}
            </div>
          ))}
        </div>
      </div>

      {reviewCount !== null && reviewCount > 0 && (
        <div className="callout warn" style={{ marginBottom: 16 }}>
          <b>{reviewCount} {reviewCount === 1 ? "item needs" : "items need"} review.</b>{" "}
          {ro ? "They are excluded from your totals until someone with write access "
                + "approves a factor match."
              : "They are excluded from your totals until you approve a factor match."}{" "}
          <button className="link" onClick={() => go("review")}>Open the review queue →</button>
        </div>
      )}

      {summary?.run && (
        <div className="card">
          <div className="card-head">
            <h2>Your footprint</h2>
            <div className="spacer" />
            <button onClick={() => go("footprint")}>See full breakdown →</button>
          </div>
          <div className="kpis">
            <div className="kpi">
              <div className="v">{fmt((summary.total_co2e || 0) / 1000, 2)}</div>
              <div className="l">tCO₂e total (location-based)</div>
            </div>
            {(summary.by_scope || []).map((r: any) => (
              <div className="kpi" key={r.scope}>
                <div className="v">{fmt(r.co2e / 1000, 2)}</div>
                <div className="l">tCO₂e Scope {r.scope}</div>
              </div>
            ))}
            <div className="kpi">
              <div className="v">{summary.coverage?.coverage_pct == null ? "—" : `${summary.coverage.coverage_pct}%`}</div>
              <div className="l">data coverage</div>
              <div className="bar"><div style={{ width: `${summary.coverage?.coverage_pct || 0}%` }} /></div>
            </div>
          </div>
          {summary.coverage?.coverage_pct_reason && (
            <p className="warn">⚠ Coverage not measured: {summary.coverage.coverage_pct_reason}.</p>
          )}
        </div>
      )}

      <div className="card">
        <h2>How this works</h2>
        <div className="grid-2" style={{ marginTop: 12 }}>
          <div>
            <b>1 · Activity data in</b>
            <p className="muted">
              You provide what your business consumed — kWh of electricity, litres of fuel,
              passenger-km flown, kg of waste. Each row is matched to a published emission factor.
            </p>
          </div>
          <div>
            <b>2 · An immutable run</b>
            <p className="muted">
              Calculating freezes a snapshot: totals, factors and coverage. Recalculating creates a
              NEW run, so a filed number can always be reproduced.
            </p>
          </div>
          <div>
            <b>3 · Disclosures out</b>
            <p className="muted">
              Every framework reads that same run, so your SECR, CSRD and CDP numbers agree by
              construction rather than by reconciliation.
            </p>
          </div>
          <div>
            <b>4 · Honest gates</b>
            <p className="muted">
              A report is only “disclosure-ready” when it can stand up. Otherwise it lists exactly
              what's missing instead of quietly filling a gap.
            </p>
          </div>
        </div>
      </div>
    </>
  );
}
