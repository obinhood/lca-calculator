import { useEffect, useRef, useState } from "react";
import { api, Entity, EntityCorrection, EntityHistory, EntityWriteResult, Settings } from "../api";
import type { Page } from "../App";
import { FACTS, factLabel, factText } from "../entityFacts";
import { Actor, When } from "./CrosswalkTable";
import EntityCorrect from "./EntityCorrect";
import type { Target } from "./EntityMove";
import EntityWithdraw from "./EntityWithdraw";
import { useScrollUp } from "./useScrollUp";

/** When, by whom and why an entity was withdrawn; nothing for a live one. */
export function Withdrawal({ e }: { e: Entity }) {
  if (!e.withdrawn_at) return null;
  return (
    <div className="muted">
      Withdrawn <When iso={e.withdrawn_at} /> by <Actor actor={e.withdrawn_actor ?? null} />:{" "}
      {e.withdrawn_reason || "no reason recorded"}
    </div>
  );
}

type Action = "correct" | "withdraw";

// One reporting entity: what it states now and as first declared, every correction between,
// and, for a credential that may write and an entity not withdrawn, correcting it and
// withdrawing it.
export default function EntityView({ settings, id, canWrite, onBack, onReadOnly, go }:
    { settings: Settings; id: number; canWrite: boolean; onBack: () => void;
      onReadOnly: (why: string) => void; go: (p: Page) => void }) {
  const [view, setView] = useState<EntityHistory | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [done, setDone] = useState<{ action: Action; r: EntityWriteResult } | null>(null);
  const [failed, setFailed] = useState<{ action: Action; error: any } | null>(null);
  // One action at a time: a correction and a withdrawal out together could answer in either
  // order, and the page would show the older one's outcome.
  const acting = useRef(false);
  const [sending, setSending] = useState<Action | "move" | null>(null);
  const [moved, setMoved] = useState<string | null>(null);
  const [moveError, setMoveError] = useState<any>(null);
  const scrollUp = useScrollUp();

  // A write reads the entity again while this is mounted: only the newest answer may set it.
  useEffect(() => {
    let live = true;
    setLoadError(null);
    api.entityHistory(settings, id)
      .then((v) => { if (live) setView(v); })
      .catch((e) => { if (live) { setView(null); setLoadError(e.message); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, id, reload]);

  const again = () => { setFailed(null); setReload((n) => n + 1); };

  const act = async (action: Action, send: () => Promise<EntityWriteResult>) => {
    if (acting.current) return;
    acting.current = true; setSending(action); setFailed(null); setMoveError(null);
    try {
      setDone({ action, r: await send() });
      // What was on screen is no longer what is stored: nothing may be corrected from it.
      setView(null);
      again();
      scrollUp();
    } catch (e: any) {
      // A 401 is App's (api.ts hands it over before this runs): it signs out.
      if (e?.status === 403) onReadOnly(e.message);
      else setFailed({ action, error: e });
    } finally {
      acting.current = false; setSending(null);
    }
  };

  // What a refused withdrawal says is in the way. The entity itself is unchanged, so it stays
  // on screen with the reason already typed, and can be withdrawn once they are moved.
  const move = async (to: Target) => {
    if (acting.current) return;
    acting.current = true; setSending("move"); setMoveError(null);
    try {
      const r = await api.moveActivities(settings, id, to.id);
      setFailed(null);
      setMoved(`Moved ${r.updated.toLocaleString()} ${r.updated === 1 ? "activity" : "activities"
        } to ${to.name}. ` +
        "A footprint already calculated stays as it is: calculate again to count them there.");
    } catch (e: any) {
      if (e?.status === 403) onReadOnly(e.message);
      else setMoveError(e);
    } finally {
      acting.current = false; setSending(null);
    }
  };

  const e = view?.entity;
  const errorOf = (a: Action) => (failed?.action === a ? failed.error : null);
  return (
    <>
      <div className="row" style={{ marginBottom: 12 }}>
        <button onClick={onBack} disabled={sending !== null}>← All entities</button>
      </div>

      {done && (
        <div className={done.r.boundary_changed ? "callout warn" : "callout info"} role="status"
             style={{ marginBottom: 16 }}>
          <b>{done.action === "correct" ? "Corrected" : "Withdrew"} {done.r.entity.name}.{" "}
            {done.r.boundary_changed ? "This changes your organisational boundary."
              : "This does not change your organisational boundary."}</b>
          <div style={{ marginTop: 6 }}>{done.r.note}</div>
          <div className="row" style={{ marginTop: 10 }}>
            {done.r.boundary_changed && (
              <button onClick={() => go("footprint")}>Calculate again</button>
            )}
            <button onClick={() => setDone(null)}>Dismiss</button>
          </div>
        </div>
      )}

      {loadError ? (
        <div className="card">
          <p className="bad" style={{ margin: 0 }}>Could not load this entity: {loadError}{" "}
            <button onClick={again}>Try again</button></p>
        </div>
      ) : !view || !e ? <p className="muted">Loading…</p> : (
        <>
          <div className="card">
            <div className="card-head">
              <h2>{e.name}</h2>
              <span className="muted">entity #{e.id}</span>
              {e.withdrawn_at && <span className="badge bad">Withdrawn</span>}
            </div>
            <Withdrawal e={e} />
            <Facts view={view} />
          </div>
          <div className="card">
            <h2>Corrections</h2>
            {view.corrections.length === 0
              ? <p className="muted" style={{ marginBottom: 0 }}>None. It stands as it was first
                  declared.</p>
              : view.corrections.map((c, i) => <Correction key={c.id} c={c} n={i + 1} />)}
          </div>
          {canWrite && !e.withdrawn_at && (
            <>
              {/* A new correction on record starts the form again: kept, what somebody else
                  corrected meanwhile would read as this user's change back. */}
              <EntityCorrect key={view.corrections.length} entity={e} busy={sending !== null}
                             sending={sending === "correct"}
                             error={errorOf("correct")}
                             onReload={again} onCorrect={(fields, reason) => act("correct",
                               () => api.correctEntity(settings, id, fields, reason))} />
              <EntityWithdraw settings={settings} entity={e} busy={sending !== null}
                              sending={sending === "withdraw"} error={errorOf("withdraw")}
                              onReload={again} moving={sending === "move"}
                              moveError={moveError} moved={moved} onMove={move}
                              onWithdraw={(reason) => act("withdraw",
                                () => api.withdrawEntity(settings, id, reason))} />
            </>
          )}
        </>
      )}
    </>
  );
}

function Facts({ view: { entity: e, as_declared: first, corrections } }: { view: EntityHistory }) {
  const both = corrections.length > 0;
  return (
    <table style={{ marginTop: 10 }}>
      <thead>
        <tr><th>Fact</th><th>{both ? "Now" : "As declared"}</th>
          {both && <th>As first declared</th>}</tr>
      </thead>
      <tbody>
        {FACTS.map(({ key, label }) => {
          const now = factText(key, e[key]), was = factText(key, first[key]);
          return (
            <tr key={key}>
              <td style={{ width: 230 }}><b>{label}</b></td>
              <td>{now}</td>
              {both && <td className={now === was ? "muted" : undefined}>{was}</td>}
            </tr>
          );
        })}
        <tr>
          <td><b>Stated by</b></td>
          <td><Actor actor={e.declared_actor} />{" "}
            <span className="muted"><When iso={e.declared_at ?? e.created_at} /></span></td>
          {both && <td><Actor actor={first.declared_actor} />{" "}
            <span className="muted"><When iso={first.declared_at ?? first.created_at} /></span></td>}
        </tr>
      </tbody>
    </table>
  );
}

// Who stated the facts last moves with every correction of one. It is the correction's own
// author and time, already on its first line.
const WHO = ["declared_actor", "declared_actor_user_id", "declared_at"];

function Correction({ c, n }: { c: EntityCorrection; n: number }) {
  return (
    <div style={{ marginTop: 12 }}>
      <b>{n}.</b> <When iso={c.at} /> by <Actor actor={c.actor} />: {c.reason}
      <table style={{ marginTop: 4 }}>
        <thead><tr><th>Fact</th><th>Before</th><th>After</th></tr></thead>
        <tbody>
          {Object.entries(c.changes).filter(([k]) => !WHO.includes(k)).map(([k, v]) => (
            <tr key={k}>
              <td style={{ width: 230 }}>{factLabel(k)}</td>
              <td>{factText(k, v.before)}</td>
              <td>{factText(k, v.after)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
