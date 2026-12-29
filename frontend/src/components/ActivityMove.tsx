import { useState } from "react";
import { NotMoved } from "./EntityMove";
import TargetSelect, { Entities, Target } from "./TargetSelect";

// Move the ticked activities to an entity, or to the organisation itself (POST
// /activities/entity). The page sends the request.
export default function ActivityMove({ entities, count, busy, sending, error, onMove, onClear }:
    { entities: Entities; count: number; busy: boolean; sending: boolean; error: any;
      onMove: (to: Target) => void; onClear: () => void }) {
  const [to, setTo] = useState<Target | null>(null);
  const rows = `${count.toLocaleString()} ticked row${count === 1 ? "" : "s"}`;
  return (
    <div className="callout" style={{ margin: "10px 0" }}>
      <TargetSelect label={`Move ${rows} to`} entities={entities} except={null} value={to}
                    busy={busy} onChange={setTo}>
        What belongs to the organisation itself is counted in full; what belongs to an entity,
        at that entity's share.
      </TargetSelect>
      <div className="row" style={{ marginTop: 8 }}>
        <button className="primary" disabled={busy || !to} onClick={() => to && onMove(to)}>
          {sending ? "Moving…" : `Move ${rows}`}
        </button>
        <button disabled={busy} onClick={onClear}>Untick them</button>
      </div>
      {error && <NotMoved error={error} />}
    </div>
  );
}
