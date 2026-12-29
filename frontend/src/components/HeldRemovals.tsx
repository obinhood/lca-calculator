import { Fragment } from "react";
import { ids } from "../activityText";
import { Entity, HeldRemoval, StillAttributed } from "../api";
import Day from "./Day";
import FinalForm from "./FinalForm";
import { Entities, entityText } from "./TargetSelect";

// The removal records in the way of withdrawing an entity, in the order they can be voided
// (POST /removals/{id}/void). One that a live record reverses is not offered: that one goes
// first, although it may belong to another entity.
export default function HeldRemovals({ entities, entity, held, busy, sending, open, error,
                                       onOpen, onReload, onVoid }:
    { entities: Entities; entity: Entity; held: StillAttributed; busy: boolean;
      sending: string | null; open: string | null; error: any;
      onOpen: (form: string | null) => void; onReload: () => void;
      onVoid: (r: HeldRemoval, reason: string) => void }) {
  const listed = held.removal_records;
  const more = held.removals - listed.filter((r) => r.entity_id === entity.id).length;
  return (
    <div style={{ marginTop: 16 }}>
      <b>Removal records: {held.removals.toLocaleString()}</b>
      <p className="muted" style={{ margin: "4px 0 0" }}>
        A removal record cannot be moved, only voided. If the removal is real, it has to be
        recorded again, for another entity or for none, and this app has no form for that: it
        is POST /removals.
      </p>
      <div className="scrolls"><table>
        <thead><tr><th>Record</th><th>Quantity</th><th></th></tr></thead>
        <tbody>
          {listed.map((r) => {
            const first = listed.filter((x) => x.reverses_record_id === r.id).map((x) => x.id);
            const form = `void ${r.id}`;
            return (
              <Fragment key={r.id}>
                <tr>
                  <td>
                    #{r.id} <b>{r.record_kind}</b>
                    {r.reverses_record_id !== null && ` of #${r.reverses_record_id}`}
                    <div className="muted">
                      {r.removal_category}, {r.method},{" "}
                      {r.as_of_date ? <Day iso={r.as_of_date} /> : "no date"}
                      {r.entity_id !== entity.id && ` · belongs to ${r.entity_id === null
                        ? "the organisation itself" : entityText(entities, r.entity_id)}`}
                    </div>
                  </td>
                  <td>{r.quantity_tco2e === null
                    ? <span className="muted">{r.null_reasons?.quantity_tco2e || "not stated"}</span>
                    : `${r.quantity_tco2e.toLocaleString(undefined,
                        { maximumFractionDigits: 20 })} tCO₂e`}</td>
                  <td>{first.length > 0
                    ? <span className="muted">Void {ids(first)} first</span>
                    : <button disabled={busy} aria-label={`Void removal record #${r.id}`}
                              aria-expanded={open === form}
                              onClick={() => onOpen(open === form ? null : form)}>Void…</button>
                  }</td>
                </tr>
                {open === form && first.length === 0 && (
                  <tr><td colSpan={3}>
                    <FinalForm title={`Void removal record #${r.id}`} kept="voided"
                               placeholder="e.g. entered for the wrong entity"
                               start="Void this record…" question={`Void removal record #${r.id}?`}
                               yes={`Yes, void #${r.id}`} doing="Voiding…" busy={busy}
                               sending={sending === form} error={error} notDone="Not voided."
                               unknown={"this record was voided. Ask again to see. Voiding it " +
                                 "again is safe: a voided record is refused, not changed."}
                               reload="Ask again what is in the way"
                               onSend={(reason) => onVoid(r, reason)}
                               onCancel={() => onOpen(null)} onReload={onReload}>
                      A voided record stays on the ledger, and no new calculation counts it.{" "}
                      <b>This is final: a void cannot be undone.</b>
                    </FinalForm>
                  </td></tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table></div>
      {more > 0 && <p className="muted">{more.toLocaleString()} more are listed once these are
        voided.</p>}
    </div>
  );
}

/** What a void did: the runs it leaves out of date, by the API's own list. */
export function removalVoided({ removal, runs_that_froze_it: runs }:
    { removal: { id: number }; runs_that_froze_it: number[] }): string {
  const one = runs.length === 1;
  return `Voided removal record #${removal.id}. ` + (runs.length === 0
    ? "No run includes it."
    : `Out of date now: run${one ? "" : "s"} ${ids(runs)}. ${one ? "It includes" : "They include"} ` +
      `this record, so ${one ? "its" : "their"} removals statement is blocked until you ` +
      "calculate again.");
}
