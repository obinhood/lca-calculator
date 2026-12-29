import { Fragment, useEffect, useRef, useState } from "react";
import { Access, Activity, api, ItemsPage, Settings, VoidActivityResult } from "../api";
import type { Page } from "../App";
import { amount } from "../activityText";
import ActivityVoid, { VoidOutcome } from "./ActivityVoid";
import { Actor, When } from "./CrosswalkTable";
import Pager from "./Pager";
import { useScrollUp } from "./useScrollUp";
import WriteAccessNote, { useWriteAccess } from "./WriteAccess";

const PAGE = 100;

// Every activity record of the organisation (GET /activities), newest first, a page at a
// time, and the one correction the API has for a wrong row: voiding it. Nothing here edits a
// quantity, because every figure a run froze keeps the row it was computed from.
//
// App mounts this afresh for each credential, so nothing one credential read, and no form it
// opened, is ever shown under another.
export default function Activities({ settings, version, access, meError, onRecheck,
                                     onChanged, go }:
    { settings: Settings; version: number; access: Access | null; meError: string | null;
      onRecheck: () => void; onChanged: () => void; go: (p: Page) => void }) {
  const { shown, canWrite, setRefused } = useWriteAccess(access);
  // null: not read, or the read failed. Never an empty list.
  const [view, setView] = useState<ItemsPage<Activity> | null>(null);
  const [offset, setOffset] = useState(0);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [open, setOpen] = useState<number | null>(null);        // the row being voided
  const [voidError, setVoidError] = useState<any>(null);
  const [outcome, setOutcome] = useState<VoidActivityResult | null>(null);
  // One void at a time: a second one's answer would replace the first one's list of runs.
  const acting = useRef(false);
  const [busy, setBusy] = useState(false);
  const scrollUp = useScrollUp();

  // Paging, a void and a reload each ask again while this is mounted: only the newest
  // answer may set the list.
  useEffect(() => {
    let live = true;
    setLoadError(null);
    api.activities(settings, PAGE, offset)
      .then((v) => { if (live) setView(v); })
      .catch((e) => { if (live) { setView(null); setLoadError(e.message); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, version, offset, reload]);

  const show = (id: number | null) => { setOpen(id); setVoidError(null); };
  const again = () => { show(null); setReload((n) => n + 1); };

  const voidRow = async (a: Activity, reason: string) => {
    if (acting.current) return;
    acting.current = true; setBusy(true); setVoidError(null);
    try {
      const r = await api.voidActivity(settings, a.id, reason);
      setOutcome(r); setOpen(null);
      // Voided here at once, so the row is not offered again if the next read fails.
      setView((v) => v && { ...v, items: v.items.map((x) => (
        x.id === r.activity.id ? { ...x, ...r.activity } : x)) });
      scrollUp();
      onChanged();
    } catch (e: any) {
      // A 401 is App's (api.ts hands it over before this runs): it signs out.
      if (e?.status === 403) { setRefused(e.message); setOpen(null); }
      else setVoidError(e);
    } finally {
      acting.current = false; setBusy(false);
    }
  };

  return (
    <>
      {outcome && <VoidOutcome r={outcome} go={go} onDismiss={() => setOutcome(null)} />}

      <WriteAccessNote shown={shown} meError={meError} onRecheck={onRecheck}
                       cannot="You can see every row, but voiding one needs a credential with write access."
                       actions="Voiding a row is offered" />

      <div className="card">
        <h2>Your activities</h2>
        <p className="lead" style={{ margin: "6px 0 12px" }}>
          Every activity row in this workspace. A row is never edited: a wrong one is voided
          and the right one uploaded, so each figure already reported keeps the row it came
          from.
        </p>

        {loadError ? (
          <p className="bad">Could not load your activities: {loadError}{" "}
            <button onClick={again}>Try again</button></p>
        ) : view === null ? (
          <p className="muted">Loading…</p>
        ) : view.total_matched === 0 ? (
          <p className="muted">No activities yet.{" "}
            {canWrite && <button className="link" onClick={() => go("data")}>
              Upload activity data</button>}</p>
        ) : (
          <>
            <Pager view={view} what="Rows" size={PAGE} asked={offset} disabled={busy}
                   onOffset={(o) => { show(null); setOffset(o); }} />
            <table>
              <thead>
                <tr><th>Activity</th><th>Quantity</th><th>Source file</th>
                  {canWrite && <th></th>}</tr>
              </thead>
              <tbody>
                {view.items.map((a) => (
                  <Fragment key={a.id}>
                    <tr>
                      <td><What a={a} /></td>
                      <td><Quantity a={a} /></td>
                      <td className="muted">{a.source_file || "—"}</td>
                      {canWrite && (
                        <td>{!a.voided_at && (
                          <button disabled={busy} aria-label={`Void activity #${a.id}`}
                                  aria-expanded={open === a.id}
                                  onClick={() => show(open === a.id ? null : a.id)}>
                            Void…
                          </button>
                        )}</td>
                      )}
                    </tr>
                    {canWrite && open === a.id && !a.voided_at && (
                      <tr><td colSpan={4}>
                        <ActivityVoid activity={a} busy={busy} error={voidError}
                                      onVoid={(reason) => voidRow(a, reason)}
                                      onCancel={() => show(null)} onReload={again} />
                      </td></tr>
                    )}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </>
        )}
      </div>
    </>
  );
}

function What({ a }: { a: Activity }) {
  return (
    <>
      #{a.id} {a.date || "no date"}{" "}
      {a.voided_at && <span className="badge bad">Voided</span>}<br />
      <b>{a.category || "no category"}</b>{a.subcategory ? `/${a.subcategory}` : ""}
      {a.geo ? ` (${a.geo})` : ""}
      <div className="muted">{a.description}</div>
      {a.voided_at && (
        <div className="muted">
          Voided <When iso={a.voided_at} /> by <Actor actor={a.voided_actor} />:{" "}
          {a.void_reason || "no reason recorded"}
        </div>
      )}
    </>
  );
}

function Quantity({ a }: { a: Activity }) {
  const stated = amount(a);
  return stated === null
    ? <span className="muted">{a.null_reasons?.quantity || "not stated"}</span>
    : <span className={a.voided_at ? "muted" : undefined}>{stated}</span>;
}
