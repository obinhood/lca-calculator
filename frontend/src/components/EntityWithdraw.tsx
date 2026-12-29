import { ReactNode, useEffect, useRef, useState } from "react";
import { ids } from "../activityText";
import { Entity } from "../api";
import RefusalNotice from "./RefusalNotice";

// What the server names when something live still counts on the entity: its ids (it lists
// the first ones) and how many there are in all.
const HELD_BY: [string, string, string][] = [
  ["activity_ids", "activities", "Activities"],
  ["removal_ids", "removals", "Removal records"],
  ["meter_ids", "meters", "Hourly meters"],
];
/** The kinds of record a refused withdrawal says are in its way; none for another refusal. */
export const heldBy = (error: any) =>
  HELD_BY.filter(([k]) => Array.isArray(error?.context?.[k]));

// Withdraw an entity declared by mistake (POST /entities/{id}/withdraw). Final, so it asks
// for the reason, says what it does, and asks once more. Once it was refused over what still
// belongs to the entity, the page puts the way out of that here too (`children`), beside the
// reason already typed. The page sends each request.
export default function EntityWithdraw({ entity, busy, sending, error, onWithdraw, onReload,
                                         children }:
    { entity: Entity; busy: boolean; sending: boolean; error: any;
      onWithdraw: (reason: string) => void; onReload: () => void; children?: ReactNode }) {
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const why = useRef<HTMLTextAreaElement>(null);
  // A refusal answers the question: withdrawing again starts from the reason.
  useEffect(() => { if (error) setConfirming(false); }, [error]);
  const held = heldBy(error);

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
        <textarea ref={why} value={reason} rows={2} disabled={busy}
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
            <button disabled={busy} autoFocus
                    onClick={() => { setConfirming(false); why.current?.focus(); }}>
              Keep it
            </button>
          </div>
        </div>
      )}

      {error && (
        <RefusalNotice error={error} answers omit={["entity_id", ...held.flatMap(([k, count]) => [k, count])]} lead={
          error.status && error.status < 500 ? "Not withdrawn."
            : "No answer from the server, so it is not known whether this was withdrawn. " +
              "Reload the entity to see."}>
          {held.map(([k, count, label]) => {
            const first: number[] = error.context[k];
            const all: number = error.context[count] ?? first.length;
            return (
              <div key={k} style={{ marginTop: 6 }}>
                {label}: {ids(first)}
                {all > first.length && ` and ${(all - first.length).toLocaleString()} more`}
              </div>
            );
          })}
          <div className="row" style={{ marginTop: 8 }}>
            <button onClick={onReload} disabled={busy}>Reload the entity</button>
          </div>
        </RefusalNotice>
      )}
      {children}
    </div>
  );
}
