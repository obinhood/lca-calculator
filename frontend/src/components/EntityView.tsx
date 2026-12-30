import { useEffect, useRef, useState } from "react";
import { api, Entity, EntityCorrection, EntityHistory, EntityWriteResult, Settings } from "../api";
import type { Page } from "../App";
import { FACTS, factLabel, factText } from "../entityFacts";
import { Actor, When } from "./CrosswalkTable";
import EntityCorrect from "./EntityCorrect";
import EntityInTheWay from "./EntityInTheWay";
import EntityWithdraw, { heldBy } from "./EntityWithdraw";
import Said, { pointAt } from "./Said";
import { useOneAtATime } from "./useOneAtATime";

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
// withdrawing it, with a way out of what a refused withdrawal says is in the way.
export default function EntityView({ settings, id, canWrite, onBack, onReadOnly, go }:
    { settings: Settings; id: number; canWrite: boolean; onBack: () => void;
      onReadOnly: (why: string) => void; go: (p: Page) => void }) {
  // The last answer read, for the whole page: what the entity states, whether it is withdrawn
  // and what still belongs to it are true together or not at all. While it is `asking` again,
  // or could not (`loadError`), this is what was so before, and nothing is said to be clear.
  const [view, setView] = useState<EntityHistory | null>(null);
  const [asking, setAsking] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [done, setDone] = useState<{ action: Action; r: EntityWriteResult } | null>(null);
  const [failed, setFailed] = useState<{ action: Action; error: any } | null>(null);
  // A withdrawal was refused over what still belongs to the entity: the way out of that is
  // offered from then on. `cleared`: what the last step of it did.
  const [inTheWay, setInTheWay] = useState(false);
  const [cleared, setCleared] = useState<{ text: string } | null>(null);
  const { sending, alone } = useOneAtATime(onReadOnly);
  const heading = useRef<HTMLHeadingElement>(null);

  // A write reads the entity again while this is mounted: only the newest answer may set it.
  useEffect(() => {
    let live = true;
    setAsking(true); setLoadError(null);
    api.entityHistory(settings, id)
      .then((v) => { if (live) { setView(v); setAsking(false); } })
      .catch((e) => { if (live) { setLoadError(e.message); setAsking(false); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, id, reload]);

  const ask = () => setReload((n) => n + 1);
  const again = () => { setFailed(null); ask(); };
  // Asked for by a button that goes with the refusal it is on.
  const reRead = () => { again(); pointAt(heading.current); };

  const act = (action: Action, send: () => Promise<EntityWriteResult>) => alone(action, async () => {
    setFailed(null);
    setDone({ action, r: await send() });
    setCleared(null);                                     // older than what was just done
    if (action === "withdraw") setInTheWay(false);
    // What was on screen is no longer what is stored: nothing may be corrected from it.
    setView(null);
    again();
  }, (error) => {
    setFailed({ action, error });
    // Once that way is offered, whatever refuses the next try may have changed what it says.
    if (action === "withdraw" && (inTheWay || heldBy(error).length > 0)) { setInTheWay(true); ask(); }
  });

  const e = view?.entity;
  const errorOf = (a: Action) => (failed?.action === a ? failed.error : null);
  return (
    <>
      <div className="row" style={{ marginBottom: 12 }}>
        <button onClick={onBack} disabled={sending !== null}>← All entities</button>
      </div>

      {done && (
        <Said of={done} className={done.r.boundary_changed ? "callout warn" : "callout info"}
              style={{ marginBottom: 16 }}>
          <b>{done.action === "correct" ? "Corrected" : "Withdrew"} {done.r.entity.name}.{" "}
            {done.r.boundary_changed ? "This changes your organisational boundary."
              : "This does not change your organisational boundary."}</b>
          <div style={{ marginTop: 6 }}>{done.r.note}</div>
          <div className="row" style={{ marginTop: 10 }}>
            {done.r.boundary_changed && (
              <button onClick={() => go("footprint")}>Calculate again</button>
            )}
            <button onClick={() => { setDone(null); pointAt(heading.current); }}>Dismiss</button>
          </div>
        </Said>
      )}

      {!view || !e ? (loadError ? (
        <div className="card">
          <p className="bad" style={{ margin: 0 }}>Could not load this entity: {loadError}{" "}
            <button onClick={again}>Try again</button></p>
        </div>
      ) : <p className="muted">Loading…</p>) : (
        <>
          {inTheWay && e.withdrawn_at && (
            <Said of={e.withdrawn_at} className="callout warn" style={{ marginBottom: 16 }}>
              <b>{e.name} has been withdrawn since.</b> Nothing is left to withdraw here.
              {cleared && <div style={{ marginTop: 6 }}>{cleared.text}</div>}
            </Said>
          )}
          <div className="card">
            <div className="card-head">
              <h2 ref={heading} tabIndex={-1}>{e.name}</h2>
              <span className="muted">entity #{e.id}</span>
              {e.withdrawn_at && <span className="badge bad">Withdrawn</span>}
            </div>
            {loadError && (
              <p className="bad">Could not load this entity again: {loadError}. What is below was
                read before, and may have changed.{" "}
                <button onClick={reRead} disabled={sending !== null}>Try again</button></p>
            )}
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
                             onReload={reRead} onCorrect={(fields, reason) => act("correct",
                               () => api.correctEntity(settings, id, fields, reason))} />
              {/* What is in the way can be taken out of it here: the entity itself is
                  unchanged, so the reason already typed stays. */}
              <EntityWithdraw entity={e} busy={sending !== null}
                              sending={sending === "withdraw"} error={errorOf("withdraw")}
                              onReload={reRead}
                              onWithdraw={(reason) => act("withdraw",
                                () => api.withdrawEntity(settings, id, reason))}>
                {inTheWay && (
                  <EntityInTheWay settings={settings} entity={e} reads={reload} done={cleared}
                                  held={asking || loadError ? null : view.still_attributed}
                                  loadError={loadError} busy={sending !== null} sending={sending}
                                  alone={alone} onAsk={again} go={go}
                                  onCleared={(text) => { setCleared({ text }); again(); }} />
                )}
              </EntityWithdraw>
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
    <div className="scrolls" style={{ marginTop: 10 }}><table>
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
    </table></div>
  );
}

// Who stated the facts last moves with every correction of one. It is the correction's own
// author and time, already on its first line.
const WHO = ["declared_actor", "declared_actor_user_id", "declared_at"];

function Correction({ c, n }: { c: EntityCorrection; n: number }) {
  return (
    <div style={{ marginTop: 12 }}>
      <b>{n}.</b> <When iso={c.at} /> by <Actor actor={c.actor} />: {c.reason}
      <div className="scrolls" style={{ marginTop: 4 }}><table>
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
      </table></div>
    </div>
  );
}
