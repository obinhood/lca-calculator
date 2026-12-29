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
// one at a time. The page asks for it again after each, with the entity itself, because the
// withdrawal is no question: once nothing is left it withdraws, for good. What the last call
// did (`done`) is the page's too: it is still to be said if the entity turns out withdrawn.
export default function EntityInTheWay({ settings, entity, reads, held, loadError, done, busy,
                                         sending, alone, onCleared, onAsk, go }:
    { settings: Settings; entity: Entity; reads: number; held: StillAttributed | null;
      loadError: string | null; done: { text: string } | null; busy: boolean;
      sending: string | null; alone: Alone; onCleared: (done: string) => void;
      onAsk: () => void; go: (p: Page) => void }) {
  // Which form is open, and why the last call was refused.
  const [open, setOpen] = useState<string | null>(null);
  const [error, setError] = useState<any>(null);
  const entities = useEntities(settings, reads);
  const heading = useRef<HTMLHeadingElement>(null);

  // Asked afresh, or with the withdrawal tried once more, no form is open and no old refusal
  // is up: it would stand beside the newer one, and take the focus from it.
  const asking = held === null, withdrawing = sending === "withdraw";
  useEffect(() => { setOpen(null); setError(null); }, [asking, withdrawing]);

  const show = (form: string | null) => { setOpen(form); setError(null); };
  const clear = (what: string, send: () => Promise<string>) => alone(what, async () => {
    setError(null);
    onCleared(await send());
  }, setError);
  // Asked for by a button that goes with what is on screen: the focus stays with the answer.
  const reAsk = () => { onAsk(); pointAt(heading.current); };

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
