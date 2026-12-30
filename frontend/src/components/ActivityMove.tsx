import { useRef } from "react";
import type { Activity } from "../api";
import { NotMoved } from "./EntityMove";
import { pointAt } from "./Said";
import { EntitiesNote, Entities, entityText, stillAPlace, Target, TargetChoice } from "./TargetSelect";

// Moves the ticked activities to an entity, or to the organisation itself (POST
// /activities/entity). The page sends the request.
//
// A bar below the rows, which stays at the bottom of the window while a row is ticked or a
// refusal is to be read. It is there before anything is ticked and never changes its height
// (styles.css), so ticking a row, choosing where to and a refusal move no row: a second click
// made at once lands on the row it was aimed at.
//
// A row that already belongs where the others go is not sent. The API would count it as moved,
// and the page would call the footprints that count it out of date, which nothing made them.
export default function ActivityMove({ entities, rows, to: asked, busy, sending, error, onTo,
                                       onMove, onClear, onReload }:
    { entities: Entities; rows: Activity[]; to: Target | null; busy: boolean; sending: boolean;
      error: any; onTo: (to: Target | null) => void; onMove: (ids: number[], to: Target) => void;
      onClear: () => void; onReload: () => void }) {
  const says = useRef<HTMLDivElement>(null);
  const count = rows.length;
  const places = new Set(rows.map((a) => a.entity_id));
  // Where every ticked row is already (null: the organisation itself), which is no place to
  // move them to. undefined while they are in several places, or none is ticked.
  const all = places.size === 1 ? [...places][0] : undefined;
  const to = asked?.id === all ? null : stillAPlace(entities, asked);
  const ids = to ? rows.filter((a) => a.entity_id !== to.id).map((a) => a.id) : [];
  // Once a place is chosen, only the rows that go there are counted.
  const going = to ? ids.length : count, stay = count - going;
  const hint = count === 0 ? "Tick the rows to move." :
    (stay > 0 && to ? `${stay.toLocaleString()} other ticked row${stay === 1 ? " belongs" : "s belong"} ` +
      `to ${to.name} already. ` : "") +
    (!to && all !== undefined ? `${count === 1 ? "It belongs" : "They all belong"} to ` +
      `${all === null ? "the organisation itself" : entityText(entities, all)} now. ` : "") +
    "What belongs to the organisation itself is counted in full; what belongs to an entity, " +
    "at that entity's share.";
  return (
    <div className="move-bar" role="group" aria-label="Move the ticked rows">
      <div className="controls">
        <label>
          <span>Move {going.toLocaleString()} ticked row{going === 1 ? "" : "s"} to</span>
          <TargetChoice entities={entities} except={all} value={to} busy={busy} onChange={onTo} />
        </label>
        <button className="primary" disabled={busy || ids.length === 0}
                onClick={() => to && onMove(ids, to)}>{sending ? "Moving…" : "Move them"}</button>
        <button disabled={busy || count === 0}
                onClick={onClear}>Untick them</button>
      </div>
      <div className="says">
        <div ref={says} tabIndex={-1}>
          {error ? <NotMoved error={error} /> : (
            <span className="muted">
              {hint}
              <EntitiesNote entities={entities} />
            </span>
          )}
        </div>
        {error && (
          <button disabled={busy}
                  onClick={() => { onReload(); if (count > 0) pointAt(says.current); }}>
            Reload the list</button>
        )}
      </div>
    </div>
  );
}
