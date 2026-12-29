import { useEffect, useState } from "react";
import { Entity, Settings } from "../api";
import EntityMove, { Target } from "./EntityMove";
import RefusalNotice from "./RefusalNotice";

// What the server names when something live still counts on the entity: its ids (it lists
// the first ones) and how many there are in all.
const HELD_BY: [string, string, string][] = [
  ["activity_ids", "activities", "Activities"],
  ["removal_ids", "removals", "Removal records"],
  ["meter_ids", "meters", "Hourly meters"],
];

// Withdraw an entity declared by mistake (POST /entities/{id}/withdraw). Final, so it asks
// for the reason, says what it does, and asks once more. Refused while activities are still
// attributed to it, it offers to move them. The page sends each request.
export default function EntityWithdraw({ settings, entity, busy, sending, error, onWithdraw,
                                         onReload, moving, moveError, moved, onMove }:
    { settings: Settings; entity: Entity; busy: boolean; sending: boolean; error: any;
      onWithdraw: (reason: string) => void; onReload: () => void;
      moving: boolean; moveError: any; moved: string | null; onMove: (to: Target) => void }) {
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  // A refusal answers the question: withdrawing again starts from the reason.
  useEffect(() => { if (error) setConfirming(false); }, [error]);
  const held = HELD_BY.filter(([k]) => Array.isArray(error?.context?.[k]));

  return (
    <div className="card">
      <h2>Withdraw this entity</h2>
      <p className="lead" style={{ marginTop: 6 }}>
        For an entity that should never have been declared. It stays in the list as withdrawn,
        with your reason, and its name can be used again. <b>This is final: a withdrawn entity
        cannot be brought back.</b> If only a fact is wrong, correct it instead.
      </p>
      <label className="field" style={{ marginTop: 12, maxWidth: 620 }}>
        Reason for withdrawing (required)
        <textarea value={reason} rows={2} disabled={busy}
                  placeholder="e.g. declared twice under two names"
                  onChange={(e) => { setReason(e.target.value); setConfirming(false); }} />
        <span className="hint">Kept with who withdrew it and when, for your organisation to
          read.</span>
      </label>

      {!confirming ? (
        <div className="row" style={{ marginTop: 12 }}>
          <button disabled={busy || !reason.trim()} onClick={() => setConfirming(true)}>
            Withdraw this entity…
          </button>
          {!reason.trim() && <span className="muted">Give a reason first.</span>}
        </div>
      ) : (
        <div className="callout warn" style={{ marginTop: 12 }}>
          <b>Withdraw {entity.name}?</b> This cannot be undone.
          <div className="row" style={{ marginTop: 10 }}>
            <button className="primary" onClick={() => onWithdraw(reason.trim())} disabled={busy}
                    style={{ background: "var(--bad)", borderColor: "var(--bad)" }}>
              {sending ? "Withdrawing…" : "Yes, withdraw it"}
            </button>
            <button onClick={() => setConfirming(false)} disabled={busy} autoFocus>
              Keep it
            </button>
          </div>
        </div>
      )}

      {moved && !error && (
        <div className="callout info" role="status" style={{ marginTop: 12 }}>{moved}</div>
      )}

      {error && (
        <RefusalNotice error={error} omit={["entity_id", ...held.flatMap(([k, count]) => [k, count])]} lead={
          error.status && error.status < 500 ? "Not withdrawn."
            : "No answer from the server, so it is not known whether this was withdrawn. " +
              "Reload the entity to see."}>
          {held.map(([k, count, label]) => {
            const ids: number[] = error.context[k];
            const all: number = error.context[count] ?? ids.length;
            return (
              <div key={k} style={{ marginTop: 6 }}>
                {label}: {ids.map((i) => `#${i}`).join(", ")}
                {all > ids.length && ` and ${(all - ids.length).toLocaleString()} more`}
              </div>
            );
          })}
          {Array.isArray(error.context?.activity_ids) && (
            <EntityMove settings={settings} entity={entity} busy={busy} sending={moving}
                        error={moveError} onMove={onMove}
                        count={error.context.activities ?? error.context.activity_ids.length} />
          )}
          <div className="row" style={{ marginTop: 8 }}>
            <button onClick={onReload} disabled={busy}>Reload the entity</button>
          </div>
        </RefusalNotice>
      )}
    </div>
  );
}
