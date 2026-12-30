import { useState } from "react";
import { Entity } from "../api";
import RefusalNotice from "./RefusalNotice";
import TargetSelect, { Entities, Target } from "./TargetSelect";

// Move every activity attributed to an entity somewhere else (POST /activities/entity), so
// it can be withdrawn. The page sends the request.
export default function EntityMove({ entities, entity, count, busy, sending, error, onMove }:
    { entities: Entities; entity: Entity; count: number; busy: boolean; sending: boolean;
      error: any; onMove: (to: Target) => void }) {
  const [to, setTo] = useState<Target | null>(null);
  const all = count === 1 ? "this activity" : `all ${count.toLocaleString()} activities`;

  return (
    <div style={{ marginTop: 10 }}>
      <TargetSelect label={`Move ${all} to`} entities={entities} except={entity.id} value={to}
                    busy={busy} onChange={setTo}>
        What belongs to the organisation itself is counted in full; what belongs to an entity,
        at that entity's share.
      </TargetSelect>
      <button style={{ marginTop: 8 }} disabled={busy || !to} onClick={() => to && onMove(to)}>
        {sending ? "Moving…" : "Move them"}
      </button>
      {error && <NotMoved error={error} />}
    </div>
  );
}

/** A move of activities that failed: refused, or not known to have happened. */
export function NotMoved({ error }: { error: any }) {
  return (
    <RefusalNotice error={error} answers lead={error.status && error.status < 500 ? "Not moved."
      : "No answer from the server, so it is not known whether they were moved. " +
        "Moving them again is safe."} />
  );
}

/** What a move did. The API says how many it moved and not which runs counted them. */
export const movedText = (updated: number, to: Target) => updated === 0
  ? `Nothing was left to move to ${to.name}.`
  : `Moved ${updated.toLocaleString()} ${updated === 1 ? "activity" : "activities"} to ${to.name}. ` +
  "A footprint already calculated stays as it is, and any that counted them is out of date: " +
  "calculate again each one you still report from.";
