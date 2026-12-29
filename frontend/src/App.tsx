import { useEffect, useRef, useState } from "react";
import {
  Access, accessFrom, api, loadSettings, onSessionGone, readOnly, saveSettings, Settings,
} from "./api";
import Landing from "./components/Landing";
import SignIn, { signedOutNotice } from "./components/SignIn";
import Homepage from "./components/Homepage";
import { Route as SiteRoute, scrollToId } from "./components/SiteChrome";
import Home from "./components/Home";
import Upload from "./components/Upload";
import Activities from "./components/Activities";
import Review from "./components/Review";
import Dashboard from "./components/Dashboard";
import Lineage from "./components/Lineage";
import Reports from "./components/Reports";
import Obligations from "./components/Obligations";
import SettingsPage from "./components/SettingsPage";
import Crosswalks from "./components/Crosswalks";
import Entities from "./components/Entities";

export type Page =
  | "home" | "data" | "activities" | "review" | "crosswalks" | "entities" | "footprint"
  | "audit" | "reports" | "obligations" | "settings";

const NAV: { group: string; items: { key: Page; label: string; ico: string }[] }[] = [
  { group: "Overview", items: [
      { key: "home", label: "Get started", ico: "🏠" } ] },
  { group: "Your data", items: [
      { key: "data", label: "Activity data", ico: "📥" },
      { key: "activities", label: "Activities", ico: "📋" },
      { key: "review", label: "Review queue", ico: "🔍" },
      { key: "crosswalks", label: "Account crosswalks", ico: "🔀" },
      { key: "entities", label: "Reporting entities", ico: "🏢" } ] },
  { group: "Carbon footprint", items: [
      { key: "footprint", label: "Footprint", ico: "📊" },
      { key: "audit", label: "Audit trail", ico: "🧾" } ] },
  { group: "Disclosures", items: [
      { key: "obligations", label: "What applies to you", ico: "⚖️" },
      { key: "reports", label: "Reports", ico: "📄" } ] },
];

// `roSub`: the same page described to a read-only credential, for a `sub` that tells the
// reader to do something only a credential with write access can do.
const TITLES: Record<Page, { title: string; sub: string; roSub?: string }> = {
  home: { title: "Get started", sub: "Your setup progress and what to do next",
          roSub: "Where this workspace's setup stands" },
  data: { title: "Activity data", sub: "Upload the energy, travel and waste data behind your footprint",
          roSub: "The energy, travel and waste data behind this footprint" },
  activities: { title: "Activities", sub: "Every row in your inventory: find some, void a wrong one, move them between entities",
                roSub: "Every row in this inventory, voided ones included" },
  review: { title: "Review queue", sub: "Approve factor matches that need a human decision",
            roSub: "Factor matches that await a human decision" },
  crosswalks: { title: "Chart-of-accounts crosswalks", sub: "Map your own ledger codes to UNSPSC, CPC, NAICS and other schemes",
                roSub: "This organisation's ledger codes mapped to UNSPSC, CPC, NAICS and other schemes" },
  entities: { title: "Reporting entities", sub: "The operations you report for: your share of each, and who controls it" },
  footprint: { title: "Carbon footprint", sub: "Your emissions inventory by scope, with coverage and data quality" },
  audit: { title: "Audit trail", sub: "Trace every number back to its source record and emission factor" },
  obligations: { title: "What applies to you", sub: "Which disclosure regimes compel a filing from your entity, and which merely apply" },
  reports: { title: "Reports", sub: "Generate a disclosure for any framework from your inventory" },
  settings: { title: "Settings", sub: "Organisation, API key and connection" },
};

// Signed-out routing. The marketing page and the auth screen are separate destinations —
// a visitor reading about the product should not be looking at a credential field, and
// someone returning to sign in should not have to scroll past a pitch. The hash keeps
// /#/signin linkable and makes the browser back button behave.
const viewFromHash = (): SiteRoute => {
  if (typeof window === "undefined") return "home";
  const h = window.location.hash;
  if (h.startsWith("#/signin")) return "signin";
  if (h.startsWith("#/platform")) return "platform";
  return "home";
};

// One credential: the server and the key together. Anything that answers for another
// one is that credential's business, not the live session's.
const credKey = (s: Settings) => `${s.baseUrl}\u0000${s.apiKey}`;

/** Why each of App's reads of the workspace last failed; absent while it answers. */
export type ReadErrors = { runs?: string; data?: string; queue?: string };
const why = (e: any) => e?.message || String(e);

export default function App() {
  const [settings, setSettings] = useState<Settings>(loadSettings);
  // The credential that is live NOW. It changes in the same call that changes `settings`,
  // not at the next render, so an answer that lands in between is already "previous".
  const liveCred = useRef<Settings>(settings);
  const [view, setView] = useState<SiteRoute>(viewFromHash);
  const [authMode, setAuthMode] = useState<"signin" | "create">("signin");
  // Set when a cross-page link targets a section; consumed AFTER that page mounts.
  const [pendingAnchor, setPendingAnchor] = useState<string | null>(null);
  const [page, setPage] = useState<Page>("home");
  const [runId, setRunId] = useState<number | undefined>(undefined);
  const [version, setVersion] = useState(0);            // bump -> siblings refetch
  // What this credential's workspace holds, each from a read of its own (below): whether
  // it has a calculation run, any activity data, and how many items await review. null
  // until that read has answered: unknown, which is not "none", so no page words it as
  // none. A failed read leaves the fact as it was and says why in `readErrors`; opening a
  // page asks again (`readAsk`).
  const [hasRun, setHasRun] = useState<boolean | null>(null);
  const [hasData, setHasData] = useState<boolean | null>(null);
  const [reviewCount, setReviewCount] = useState<number | null>(null);
  const [readErrors, setReadErrors] = useState<ReadErrors>({});
  const [readAsk, setReadAsk] = useState(0);
  // What this credential may do, from GET /me. null until asked, and when /me cannot be
  // read: pages then show their controls and the API's write gate decides. `meError` is
  // why /me could not be read, so Settings can say so instead of claiming anything.
  const [access, setAccess] = useState<Access | null>(null);
  const [meError, setMeError] = useState<string | null>(null);
  const [meAsk, setMeAsk] = useState(0);                // moved by `recheck`: ask /me again
  // Whether a read made with this credential has answered (/me, /runs or the review
  // queue): that is what says its workspace exists and it reaches it. Until one has, that
  // is unknown, which is not the same as "not created".
  const [reached, setReached] = useState(false);

  const [notice, setNotice] = useState<string | null>(null);

  const bump = () => setVersion((v) => v + 1);
  // Uses only the ref and state setters, so a closure from any render does the same thing.
  const adopt = (s: Settings) => { liveCred.current = s; saveSettings(s); setSettings(s); };
  const update = (s: Settings) => {
    // A NEW key is a new session: the previous one's notice (why it ended) and page are
    // not this one's. A base-URL edit, or signing out, keeps the page it is on.
    if (s.apiKey && s.apiKey !== liveCred.current.apiKey) { setNotice(null); setPage("home"); }
    adopt(s);
  };

  useEffect(() => {
    const onHash = () => setView(viewFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  const goAuth = (mode: "signin" | "create") => {
    setAuthMode(mode);
    window.location.hash = "#/signin";
    setView("signin");
  };

  // Cross-page navigation that can also land on a section. The scroll is deferred a frame
  // because the target page has not mounted yet at the moment the click is handled.
  const navigate = (route: SiteRoute, anchor?: string) => {
    if (route === "signin") { goAuth("signin"); return; }
    setNotice(null);
    window.location.hash = route === "home" ? "#/" : `#/${route}`;
    setView(route);
    // Scrolling here would aim at a page React has not committed yet, so the target does
    // not exist and the scroll silently lands at the top. Hand it to an effect that runs
    // after the new page has mounted instead.
    if (anchor) setPendingAnchor(anchor);
    else window.scrollTo(0, 0);
  };

  useEffect(() => {
    if (!pendingAnchor) return;
    scrollToId(pendingAnchor);
    setPendingAnchor(null);
  }, [pendingAnchor, view]);
  const goLanding = () => {
    // replaceState rather than clearing the hash, so leaving the auth screen does not
    // push an extra entry the back button has to climb through.
    history.replaceState(null, "", window.location.pathname + window.location.search);
    // Clearing the notice matters: a dead key PINS the user to the auth screen so the
    // explanation has somewhere to live, and without this "Back to site" would be a
    // button that visibly does nothing.
    setNotice(null);
    setView("home");
  };

  // A stored key can be DEAD: revoked, expired, its user suspended, rotated, or unknown
  // because the demo database was reset by a redeploy. Without this the app would sail
  // past the sign-in screen on a saved key and then fail every action with no
  // explanation. Built from the LIVE settings, not a render's copy, so it can only ever
  // clear the key that is current.
  const signOut = (why: string) => {
    adopt({ ...liveCred.current, apiKey: "" });
    setNotice(why);
  };

  // THE one place a 401 is acted on, for every request any page makes (api.ts calls it
  // before the request throws). Only a 401 for the LIVE credential ends the session: one
  // that answers a credential the user has already left (an upload started before signing
  // into another workspace, say) is that credential's, and signing out on it would end
  // the new session and erase its key.
  useEffect(() => {
    onSessionGone((e, sentWith) => {
      if (credKey(sentWith) !== credKey(liveCred.current)) return;
      signOut(signedOutNotice(e.message));
    });
    return () => onSessionGone(null);
  }, []);

  // Forgotten the moment the credential changes, so a previous user's access never governs
  // the next one's controls. The same goes for what the previous credential's WORKSPACE
  // had: its selected run (another tenant's id, which this one cannot read), whether it
  // had data or a run, and its review count. hasData was only ever set, never cleared, so
  // an empty workspace showed "Add your activity data" as done after signing in over one
  // that had data. They return to unknown, not to "none": nothing has been read for this
  // credential yet. An effect of its own: asking /me again is not a new credential, and
  // must not drop the run the user picked.
  useEffect(() => {
    setAccess(null);
    setMeError(null);
    setReached(false);
    setRunId(undefined);
    setHasData(null);
    setHasRun(null);
    setReviewCount(null);
    setReadErrors({});
  }, [settings.apiKey, settings.baseUrl]);

  // GET /me, once per credential, and again after an ask failed when the user opens a
  // page or asks to check again (`meAsk`). Asked only once, one transient failure withheld
  // a writer's crosswalk controls, and kept Settings at "Not confirmed", until the next
  // sign-in. An answer that lands after the credential changed is the PREVIOUS
  // credential's, and one for a superseded ask is stale: neither may set this one's
  // access. Without the guard, a slow /me for a read-only key answered after switching to
  // a write key marked the new session read-only, under the old credential's name. (A 401
  // is onSessionGone's, which applies the same rule.)
  useEffect(() => {
    if (!settings.apiKey) return;
    let live = true;
    api.me(settings).then((me) => { if (live) { setAccess(accessFrom(me)); setReached(true); } })
      .catch((e) => { if (live) setMeError(e?.message || String(e)); });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, meAsk]);

  // Drives the sidebar badge + the Get-started checklist, and validates the key (a 401
  // here signs out through onSessionGone). Same guard as above: a late answer for a
  // previous credential, or an older refetch, must not set this credential's checklist.
  useEffect(() => {
    if (!settings.apiKey) return;
    let live = true;
    api.runs(settings)
      .then((r) => {
        if (!live) return;
        setReached(true);
        setHasRun(r.runs.length > 0);
        setReadErrors((x) => ({ ...x, runs: undefined }));
      })
      .catch((e) => { if (live) setReadErrors((x) => ({ ...x, runs: why(e) })); });
    // Whether there is activity data is the activity count's to say. It was inferred from a
    // run or a queued item, so an upload whose every row matched a factor, not calculated
    // yet, read as no data at all.
    api.activityCount(settings)
      .then((n) => {
        if (!live) return;
        setReached(true);
        setHasData(n > 0);
        setReadErrors((x) => ({ ...x, data: undefined }));
      })
      .catch((e) => { if (live) setReadErrors((x) => ({ ...x, data: why(e) })); });
    api.reviewQueue(settings)
      // total_matched, not the page length: the badge counts the whole queue, so it no
      // longer under-reports once the queue is larger than one page.
      .then((q) => {
        if (!live) return;
        setReached(true);
        setReviewCount(q.page.total_matched);
        setReadErrors((x) => ({ ...x, queue: undefined }));
      })
      .catch((e) => { if (live) setReadErrors((x) => ({ ...x, queue: why(e) })); });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, version, readAsk]);

  // Ask /me again. Only setters, so a closure from any render does the same thing.
  const recheck = () => { setMeError(null); setMeAsk((n) => n + 1); };
  // Ask the workspace reads again, the same way.
  const reread = () => { setReadErrors({}); setReadAsk((n) => n + 1); };
  // Opening a page asks again whatever last failed: /me, and the workspace reads. Asked
  // only once, one transient failure stood until the next sign-in (/me) or the next write
  // (the reads, which kept "no calculation run yet" on Reports over a workspace with runs).
  const openPage = (p: Page) => {
    setPage(p);
    if (meError) recheck();
    if (Object.values(readErrors).some(Boolean)) reread();
  };

  // Which run the pages show. A click whose answer picks a run (a calculation, the sample
  // data) claims the pick when it is made, and a later claim, or a run picked by hand,
  // supersedes it. Without this, a calculation that answered after the user had picked
  // another run replaced that pick, and of two calculations the one answering last won.
  const runPicks = useRef(0);
  const claimRun = () => ++runPicks.current;
  const pickRun = (id?: number, claim?: number) => {
    if (claim === undefined) runPicks.current += 1;
    else if (claim !== runPicks.current) return;
    setRunId(id);
  };

  // Every callback App hands a page belongs to the credential of the render that made it.
  // A page can call one long after: a calculation or an upload answers seconds later, and
  // by then the user may have signed out and into another workspace. Such a call is the
  // previous credential's, and must not set the next one's run, checklist or page.
  const mine = credKey(settings);
  const scoped = <A extends unknown[]>(f: (...a: A) => void) => (...a: A) => {
    if (credKey(liveCred.current) === mine) f(...a);
  };
  const go = scoped(openPage);
  const selectRun = scoped(pickRun);
  const changed = scoped(bump);
  const checkAgain = scoped(recheck);

  if (!settings.apiKey) {
    // A dead key drops the user straight onto the auth screen with the reason, rather
    // than onto the marketing page, where the explanation would have nowhere to live.
    if (view === "signin" || notice) {
      return <SignIn settings={settings} onChange={update} onBack={goLanding}
                     notice={notice} initialMode={authMode} />;
    }
    const chrome = {
      onSignIn: () => goAuth("signin"),
      onGetStarted: () => goAuth("create"),
      onNavigate: navigate,
    };
    return view === "platform" ? <Landing {...chrome} /> : <Homepage {...chrome} />;
  }

  const t = TITLES[page];
  const ro = readOnly(access);
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="logo">
          <span className="mark">🌿</span>
          <span><b>Carbon Platform</b><span>audit-grade accounting</span></span>
        </div>

        {NAV.map((g) => (
          <div key={g.group}>
            <div className="nav-label">{g.group}</div>
            {g.items.map((it) => (
              <button key={it.key}
                      className={"nav-item" + (page === it.key ? " active" : "")}
                      onClick={() => openPage(it.key)}>
                <span className="ico">{it.ico}</span>{it.label}
                {it.key === "review" && reviewCount !== null && reviewCount > 0 && (
                  <span className="count">{reviewCount}</span>
                )}
                {it.key === "review" && reviewCount === null && readErrors.queue && (
                  <span className="count" title={`Could not read the review queue: ${readErrors.queue}`}>?</span>
                )}
              </button>
            ))}
          </div>
        ))}

        <div className="sidebar-foot">
          <button className={"nav-item" + (page === "settings" ? " active" : "")}
                  onClick={() => openPage("settings")}>
            <span className="ico">⚙️</span>Settings
          </button>
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <div>
            <h1>{t.title}</h1>
            <div className="sub">{ro && t.roSub ? t.roSub : t.sub}</div>
          </div>
          <div className="spacer" />
          {hasRun === true && page !== "home" && (
            <span className="badge brand">{runId ? `Run #${runId}` : "Latest run"}</span>
          )}
          {access && !access.mayWrite && (
            <span className="badge warn" title={access.why} style={{ marginLeft: 8 }}>
              Read-only
            </span>
          )}
        </header>

        <div className="content">
          {page === "home" && (
            <Home settings={settings} go={go} version={version}
                  hasData={hasData} hasRun={hasRun} reviewCount={reviewCount}
                  readErrors={readErrors}
                  onChanged={scoped(() => { setHasData(true); setHasRun(true); bump(); })}
                  onSelectRun={selectRun} claimRun={claimRun} reached={reached} access={access}
                  meError={meError} />
          )}
          {page === "data" && (
            <Upload settings={settings} go={go} access={access}
                    onChanged={scoped(() => { setHasData(true); bump(); })} />
          )}
          {page === "activities" && (
            <Activities key={mine} settings={settings} version={version} access={access}
                        meError={meError} onRecheck={checkAgain} onChanged={changed} go={go} />
          )}
          {page === "review" && (
            <Review settings={settings} version={version} onChanged={changed} access={access} />
          )}
          {page === "crosswalks" && (
            <Crosswalks settings={settings} version={version} access={access} meError={meError}
                        onRecheck={checkAgain} />
          )}
          {page === "entities" && (
            <Entities key={mine} settings={settings} version={version} access={access}
                      meError={meError} onRecheck={checkAgain} go={go} />
          )}
          {page === "footprint" && (
            <Dashboard settings={settings} runId={runId} onSelectRun={selectRun}
                       claimRun={claimRun} version={version}
                       onChanged={scoped(() => { setHasRun(true); bump(); })} go={go}
                       access={access} />
          )}
          {page === "audit" && <Lineage settings={settings} runId={runId} version={version} />}
          {page === "obligations" && (
            <Obligations settings={settings} go={go} version={version} access={access} />
          )}
          {page === "reports" && (
            <Reports settings={settings} runId={runId} go={go} hasRun={hasRun} access={access} />
          )}
          {page === "settings" && (
            <SettingsPage settings={settings} onChange={scoped(update)} onSaved={changed}
                          access={access} meError={meError} onRecheck={checkAgain} />
          )}
        </div>
      </div>
    </div>
  );
}
