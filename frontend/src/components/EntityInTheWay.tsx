import { useEffect, useRef, useState } from "react";
import { api, Entity, Settings, StillAttributed } from "../api";
import type { Page } from "../App";
import EntityMove, { movedText } from "./EntityMove";
import HeldMeters from "./HeldMeters";
import HeldRemovals, { removalVoided } from "./HeldRemovals";
import Said, { pointAt } from "./Said";
import { Entities, useEntities } from "./TargetSelect";
import type { Alone } from "./useOneAtATime";

// What stands in the way of withdrawing an entity, and the calls that take it out of the way,
// one at a time. It is asked for again after each (GET /entities/{id}/history), because the
// withdrawal itself is no question: once nothing is left it withdraws, for good.
//
// The page mounts this once a withdrawal was refused; `refusals` counts them.
export default function EntityInTheWay({ settings, entity, refusals, busy, sending, alone,
                                         onCleared, go }:
    { settings: Settings; entity: Entity; refusals: number; busy: boolean;
      sending: string | null; alone: Alone; onCleared: () => void; go: (p: Page) => void }) {
  // null: not read, or the read failed. Never "nothing is in the way".
  const [held, setHeld] = useState<StillAttributed | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  // Which form is open, what the last action did, and why the last one was refused.
  const [open, setOpen] = useState<string | null>(null);
  const [done, setDone] = useState<{ text: string } | null>(null);
  const [error, setError] = useState<any>(null);
  const entities = useEntities(settings);
  const heading = useRef<HTMLHeadingElement>(null);

  // Asked afresh, by a button here or by a withdrawal refused once more, no form is open and
  // no old refusal is up: put back with the new list, either would take the focus.
  useEffect(() => {
    let live = true;
    setHeld(null); setLoadError(null); show(null);
    api.entityHistory(settings, entity.id)
      .then((v) => { if (live) setHeld(v.still_attributed); })
      .catch((e) => { if (live) { setHeld(null); setLoadError(e.message); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, entity.id, refusals, reload]);

  const show = (form: string | null) => { setOpen(form); setError(null); };
  const askAgain = () => setReload((n) => n + 1);
  const clear = (what: string, send: () => Promise<string>) => alone(what, async () => {
    setError(null);
    setDone({ text: await send() });
    onCleared();
    askAgain();
  }, setError);
  // Asked for by a button that goes with what is on screen: the focus stays with the answer.
  const reAsk = () => { askAgain(); pointAt(heading.current); };

  return (
    <div style={{ marginTop: 16 }}>
      <h3 ref={heading} tabIndex={-1}>In the way of withdrawing {entity.name}</h3>
      {done && <Said of={done} className="callout info" style={{ marginTop: 10 }}>{done.text}</Said>}
      {loadError ? (
        <p className="bad">Could not read what is still in the way: {loadError}{" "}
          <button onClick={reAsk} disabled={busy}>Ask again</button></p>
      ) : held === null ? (
        <p className="muted">Asking what is still in the way…</p>
      ) : (
        <StillInTheWay {...{ settings, entities, entity, held, busy, sending, open, error, go }}
                       onOpen={show} onReload={reAsk} onClear={clear} />
      )}
    </div>
  );
}

/** What was read, and a way out for each kind of it. */
export function StillInTheWay({ settings, entities, entity, held, busy, sending, open, error, go,
                                onOpen, onReload, onClear }:
    { settings: Settings; entities: Entities; entity: Entity; held: StillAttributed; busy: boolean;
      sending: string | null; open: string | null; error: any; go: (p: Page) => void;
      onOpen: (form: string | null) => void; onReload: () => void;
      onClear: (what: string, send: () => Promise<string>) => void }) {
  if (held.activities === 0 && held.removals === 0 && held.meters === 0) {
    return <p style={{ marginBottom: 0 }}>Nothing that counts
      belongs to it any more. You can withdraw it above.</p>;
  }
  const forms = { entities, entity, held, busy, sending, open, error, onOpen, onReload };
  return (
    <>
      {held.activities > 0 && (
        <>
          <EntityMove entities={entities} entity={entity} count={held.activities} busy={busy}
                      sending={sending === "move"} error={open === null ? error : null}
                      onMove={(to) => { onOpen(null); onClear("move", async () => movedText(
                        (await api.moveActivities(settings, entity.id, to.id)).updated, to)); }} />
          <p className="muted">
            To move only some of them, open{" "}
            <button className="link" onClick={() => go("activities")}>Activities</button>, show
            the rows of this entity, and tick the ones to move.
          </p>
        </>
      )}
      {held.removals > 0 && (
        <HeldRemovals {...forms}
                      onVoid={(r, reason) => onClear(`void ${r.id}`, async () => removalVoided(
                        await api.voidRemoval(settings, r.id, reason)))} />
      )}
      {held.meters > 0 && (
        <HeldMeters {...forms}
                    onMove={(m, to, reason) => onClear(`move meter ${m.id}`, async () => {
                      await api.moveMeter(settings, m.id, to.id, reason);
                      return `Meter ${m.metering_point} (#${m.id}) is registered for ${to.name} ` +
                        "now. The hourly report reads the register as it stands, so it " +
                        "changes for every period this meter's days touch.";
                    })}
                    onWithdraw={(m, reason) => onClear(`withdraw meter ${m.id}`, async () => {
                      await api.withdrawMeter(settings, m.id, reason);
                      return `Withdrew meter ${m.metering_point} (#${m.id}). No period ` +
                        "expects it any more.";
                    })} />
      )}
    </>
  );
}
