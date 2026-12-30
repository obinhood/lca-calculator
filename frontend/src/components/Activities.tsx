import { Fragment, useEffect, useRef, useState } from "react";
import { Access, Activity, api, ItemsPage, Settings, VoidActivityResult } from "../api";
import type { Page } from "../App";
import { FilterForm, filterOf, matchText, narrows, NO_FILTER } from "../activityFilter";
import { amount } from "../activityText";
import ActivityFilters from "./ActivityFilters";
import ActivityMove from "./ActivityMove";
import ActivityVoid, { VoidOutcome } from "./ActivityVoid";
import { Actor, When } from "./CrosswalkTable";
import Day from "./Day";
import { movedText } from "./EntityMove";
import Pager from "./Pager";
import Said, { clearOfBar, pointAt } from "./Said";
import { Entities, entityText, Target, useEntities } from "./TargetSelect";
import { useOneAtATime } from "./useOneAtATime";
import WriteAccessNote, { useWriteAccess } from "./WriteAccess";

const PAGE = 100;

// The activity records of the organisation (GET /activities), all of them or those a filter
// picks, newest first, a page at a time; the one correction the API has for a wrong row,
// voiding it; and moving ticked rows to another entity. Nothing here edits a quantity,
// because every figure a run froze keeps the row it was computed from.
//
// App mounts this afresh for each credential, so nothing one credential read, and no form it
// opened, is ever shown under another.
export default function Activities({ settings, version, access, meError, onRecheck,
                                     onChanged, go }:
    { settings: Settings; version: number; access: Access | null; meError: string | null;
      onRecheck: () => void; onChanged: () => void; go: (p: Page) => void }) {
  const { shown, canWrite, refused, setRefused } = useWriteAccess(access);
  // null: not read, or the read failed. Never an empty list.
  const [view, setView] = useState<ItemsPage<Activity> | null>(null);
  const [offset, setOffset] = useState(0);
  const [filter, setFilter] = useState<FilterForm>(NO_FILTER);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [open, setOpen] = useState<number | null>(null);        // the row being voided
  const [voidError, setVoidError] = useState<any>(null);
  const [outcome, setOutcome] = useState<VoidActivityResult | null>(null);
  const [ticked, setTicked] = useState<number[]>([]);
  const [to, setTo] = useState<Target | null>(null);             // where the ticked rows go
  const [moveError, setMoveError] = useState<any>(null);
  const [moved, setMoved] = useState<{ text: string } | null>(null);
  const { sending, alone } = useOneAtATime(setRefused);
  const busy = sending !== null;
  const entities = useEntities(settings, reload);
  const heading = useRef<HTMLHeadingElement>(null);
  const pressed = useRef<HTMLInputElement | null>(null);         // the tick box pressed last

  // Paging, a filter, a write and a reload each ask again while this is mounted: only the
  // newest answer may set the list.
  useEffect(() => {
    let live = true;
    setLoadError(null);
    api.activities(settings, PAGE, offset, filterOf(filter))
      .then((v) => { if (live) setView(v); })
      .catch((e) => { if (live) { setView(null); setLoadError(e.message); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, version, offset, filter, reload]);

  const show = (id: number | null) => { setOpen(id); setVoidError(null); };
  const tick = (ids: number[]) => { setTicked(ids); setMoveError(null); };
  const leave = () => { show(null); tick([]); };         // the rows on screen are going
  const again = () => { leave(); setReload((n) => n + 1); };
  // Rows of another filter are not left up under this one while it is asked for.
  const filterBy = (f: FilterForm) => { leave(); setView(null); setOffset(0); setFilter({ ...f }); };
  // The buttons of these three go with what they are on: the focus goes to the list instead.
  const toList = () => pointAt(heading.current);
  const everyRow = () => { filterBy(NO_FILTER); toList(); };
  const readAgain = () => { again(); toList(); };
  const dismiss = () => { setOutcome(null); setMoved(null); toList(); };

  // Only a live row on screen is ever moved, whatever was ticked before it changed.
  const live = (view?.items ?? []).filter((a) => !a.voided_at).map((a) => a.id);
  const chosen = live.filter((id) => ticked.includes(id));
  const rows = (view?.items ?? []).filter((a) => chosen.includes(a.id));

  // The bar that moves them stays in the window while there is something to do in it: with
  // nothing ticked it would cover the rows to say so. It may come up over the row just ticked.
  const moving = chosen.length > 0 || moveError !== null;
  useEffect(() => { if (moving) clearOfBar(pressed.current); }, [moving]);
  // It goes back below the list with the button pressed in it: the focus stays with the rows,
  // on the box pressed last, and none of them moves.
  const untick = () => {
    tick([]);
    (pressed.current?.isConnected ? pressed.current : heading.current)?.focus({ preventScroll: true });
  };
  // The rows that are still there stay ticked: a voided or erased one is none of `live`.
  const readRows = () => {
    setMoveError(null); setReload((n) => n + 1);
    if (chosen.length === 0) toList();
  };

  // What a write did is on screen at once, so no row reads as it was if the next read fails.
  const wrote = (ids: number[], now: Partial<Activity>) => {
    setView((v) => v && { ...v, items: v.items.map((x) => (
      ids.includes(x.id) ? { ...x, ...now } : x)) });
    onChanged();
  };

  const voidRow = (a: Activity, reason: string) => alone("void", async () => {
    setVoidError(null);
    const r = await api.voidActivity(settings, a.id, reason);
    setOutcome(r); setMoved(null); setOpen(null);
    wrote([r.activity.id], r.activity);
  }, setVoidError);

  const move = (ids: number[], to: Target) => alone("move", async () => {
    setMoveError(null);
    const r = await api.moveTheseActivities(settings, ids, to.id);
    setMoved({ text: movedText(r.updated, to) }); setOutcome(null); setTicked([]); setTo(null);
    wrote(ids, { entity_id: to.id });
  }, (e) => {
    setMoveError(e);
    // The refusal names the rows somebody else voided or erased meanwhile: left ticked, they
    // would have the next move refused too, and the other rows with them.
    const gone: number[] = e?.context?.activity_ids ?? [];
    setTicked((ids) => ids.filter((id) => !gone.includes(id)));
  });

  const filtered = narrows(filter);

  return (
    <>
      {outcome && <VoidOutcome r={outcome} go={go} onDismiss={dismiss} />}
      {moved && (
        <Said of={moved} className="callout info" style={{ marginBottom: 16 }}>
          {moved.text}
          <div className="row" style={{ marginTop: 10 }}>
            <button onClick={() => go("footprint")}>Calculate again</button>
            <button onClick={dismiss}>Dismiss</button>
          </div>
        </Said>
      )}

      <WriteAccessNote shown={shown} meError={meError} refused={refused} onRecheck={onRecheck}
                       cannot="You can see every row, but voiding or moving one needs a credential with write access."
                       actions="Voiding and moving rows are offered" />

      <div className="card">
        <h2 ref={heading} tabIndex={-1}>Your activities</h2>
        <p className="lead" style={{ margin: "6px 0 12px" }}>
          Every activity row in this workspace. A row is never edited: a wrong one is voided
          and the right one uploaded, so each figure already reported keeps the row it came
          from.
        </p>
        {(filtered || view?.total_matched !== 0) && (
          <ActivityFilters entities={entities} shown={filter} busy={busy} onShow={filterBy}
                           onEvery={everyRow} />
        )}

        {loadError ? (
          <p className="bad">Could not load your activities: {loadError}{" "}
            <button onClick={readAgain}>Try again</button></p>
        ) : view === null ? (
          <p className="muted">Loading…</p>
        ) : view.total_matched === 0 && filtered ? (
          <p className="muted">No row matches. <button className="link"
            onClick={everyRow}>Show every row</button></p>
        ) : view.total_matched === 0 ? (
          <p className="muted">No activities yet.{" "}
            {canWrite && <button className="link" onClick={() => go("data")}>
              Upload activity data</button>}</p>
        ) : (
          <>
            <Pager view={view} what={filtered ? "Matching rows" : "Rows"} size={PAGE}
                   asked={offset} disabled={busy}
                   onOffset={(o) => { leave(); setOffset(o); }} />
            <div className={moving ? "rows moving" : "rows"}><div className="scrolls"><table>
              <thead>
                <tr>
                  {canWrite && (
                    <th><input type="checkbox" disabled={busy || live.length === 0}
                               aria-label="Tick every row on this page that is not voided"
                               checked={live.length > 0 && chosen.length === live.length}
                               onChange={(e) => { pressed.current = e.target;
                                                    tick(e.target.checked ? live : []); }} /></th>
                  )}
                  <th>Activity</th><th>Quantity</th><th>Belongs to</th><th>Source file</th>
                  {canWrite && <th></th>}</tr>
              </thead>
              <tbody>
                {view.items.map((a) => (
                  <Fragment key={a.id}>
                    <tr>
                      {canWrite && (
                        <td>{!a.voided_at && (
                          <input type="checkbox" disabled={busy} checked={chosen.includes(a.id)}
                                 aria-label={`Tick activity #${a.id}`}
                                 onChange={(e) => { pressed.current = e.target;
                                   tick(e.target.checked ? [...chosen, a.id]
                                     : chosen.filter((id) => id !== a.id)); }} />
                        )}</td>
                      )}
                      <td><What a={a} /></td>
                      <td><Quantity a={a} /></td>
                      <td><Whose a={a} entities={entities} /></td>
                      <td className="muted" style={{ overflowWrap: "anywhere" }}>
                        {a.source_file || "—"}</td>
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
                      <tr><td colSpan={6}>
                        <ActivityVoid activity={a} busy={busy} sending={sending === "void"}
                                      error={voidError}
                                      onVoid={(reason) => voidRow(a, reason)}
                                      onCancel={() => show(null)} onReload={again} />
                      </td></tr>
                    )}
                  </Fragment>
                ))}
              </tbody>
            </table></div>
            {canWrite && (
              <ActivityMove entities={entities} rows={rows} to={to} busy={busy}
                            sending={sending === "move"} error={moveError} onTo={setTo}
                            onMove={move} onClear={untick}
                            onReload={readRows} />
            )}</div>
          </>
        )}
      </div>
    </>
  );
}

function What({ a }: { a: Activity }) {
  return (
    <>
      #{a.id} {a.date ? <Day iso={a.date} /> : "no date"}{" "}
      {a.voided_at && <span className="badge bad">Voided</span>}<br />
      <b>{a.category || "no category"}</b>{a.subcategory ? `/${a.subcategory}` : ""}
      {a.geo ? ` (${a.geo})` : ""}
      <div className="muted">{a.description}</div>
      {(a.coverage_start || a.coverage_end) && (
        <div className="muted">
          Covers {a.coverage_start ? <Day iso={a.coverage_start} /> : "no first day stated"} to{" "}
          {a.coverage_end ? <Day iso={a.coverage_end} /> : "no last day stated"}
        </div>
      )}
      <div className="muted">{matchText(a.mapping_status)}</div>
      {a.voided_at && (
        <div className="muted">
          Voided <When iso={a.voided_at} /> by <Actor actor={a.voided_actor} />:{" "}
          {a.void_reason || "no reason recorded"}
        </div>
      )}
    </>
  );
}

function Whose({ a, entities }: { a: Activity; entities: Entities }) {
  return <>{a.entity_id === null ? "The organisation itself" : entityText(entities, a.entity_id)}</>;
}

function Quantity({ a }: { a: Activity }) {
  const stated = amount(a);
  return stated === null
    ? <span className="muted">{a.null_reasons?.quantity || "not stated"}</span>
    : <span className={a.voided_at ? "muted" : undefined}>{stated}</span>;
}
