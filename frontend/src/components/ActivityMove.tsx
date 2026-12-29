import { useRef } from "react";
import { NotMoved } from "./EntityMove";
import { pointAt } from "./Said";
import { EntitiesNote, Entities, Target, TargetChoice } from "./TargetSelect";

// Moves the ticked activities to an entity, or to the organisation itself (POST
// /activities/entity). The page sends the request.
//
// A bar below the rows that stays at the bottom of the window. It is there before anything is
// ticked and never changes its height (styles.css), so ticking a row, choosing where to and a
// refusal move no row: a second click made at once lands on the row it was aimed at.
export default function ActivityMove({ entities, count, to, busy, sending, error, onTo, onMove,
                                       onClear, onReload }:
    { entities: Entities; count: number; to: Target | null; busy: boolean; sending: boolean;
      error: any; onTo: (to: Target | null) => void; onMove: (to: Target) => void;
      onClear: () => void; onReload: () => void }) {
  const says = useRef<HTMLDivElement>(null);
  return (
    <div className="move-bar" role="group" aria-label="Move the ticked rows">
      <div className="controls">
        <label>
          <span>Move {count.toLocaleString()} ticked row{count === 1 ? "" : "s"} to</span>
          <TargetChoice entities={entities} except={null} value={to} busy={busy} onChange={onTo} />
        </label>
        <button className="primary" disabled={busy || count === 0 || !to}
                onClick={() => to && onMove(to)}>{sending ? "Moving…" : "Move them"}</button>
        <button disabled={busy || count === 0}
                onClick={() => { onClear(); pointAt(says.current); }}>Untick them</button>
      </div>
      <div className="says">
        <div ref={says} tabIndex={-1}>
          {error ? <NotMoved error={error} /> : (
            <span className="muted">
              {count === 0 ? "Tick the rows to move." : "What belongs to the organisation itself " +
                "is counted in full; what belongs to an entity, at that entity's share."}
              <EntitiesNote entities={entities} />
            </span>
          )}
        </div>
        {error && (
          <button disabled={busy} onClick={() => { onReload(); pointAt(says.current); }}>
            Reload the list</button>
        )}
      </div>
    </div>
  );
}
