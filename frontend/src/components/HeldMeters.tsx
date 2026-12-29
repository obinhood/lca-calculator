import { Fragment, useState } from "react";
import { Entity, HeldMeter, StillAttributed } from "../api";
import Day from "./Day";
import FinalForm from "./FinalForm";
import RefusalNotice from "./RefusalNotice";
import { useOpener } from "./Said";
import TargetSelect, { Entities, Target } from "./TargetSelect";

// The hourly meters in the way of withdrawing an entity: registered for another one, or for
// none (POST /hourly/meters/{id}/correct), or withdrawn when registered by mistake
// (POST /hourly/meters/{id}/withdraw), which is final.
export default function HeldMeters({ entities, entity, held, busy, sending, open, error, onOpen,
                                     onReload, onMove, onWithdraw }:
    { entities: Entities; entity: Entity; held: StillAttributed; busy: boolean;
      sending: string | null; open: string | null; error: any;
      onOpen: (form: string | null) => void; onReload: () => void;
      onMove: (m: HeldMeter, to: Target, reason: string) => void;
      onWithdraw: (m: HeldMeter, reason: string) => void }) {
  const more = held.meters - held.meter_records.length;
  return (
    <div style={{ marginTop: 16 }}>
      <b>Hourly meters: {held.meters.toLocaleString()}</b>
      <div className="scrolls"><table>
        <thead><tr><th>Meter</th><th>Active</th><th></th></tr></thead>
        <tbody>
          {held.meter_records.map((m) => {
            const move = `move meter ${m.id}`, withdraw = `withdraw meter ${m.id}`;
            return (
              <Fragment key={m.id}>
                <tr>
                  <td>#{m.id} <b>{m.metering_point}</b>
                    {m.label && <div className="muted">{m.label}</div>}</td>
                  <td>{m.active_from ? <>from <Day iso={m.active_from} /></>
                    : "no first day stated"}{m.active_to && <> to <Day iso={m.active_to} /></>}</td>
                  <td>
                    <div className="row">
                      {([[move, "Move"], [withdraw, "Withdraw"]]).map(([form, verb]) => (
                        <button key={form} disabled={busy} aria-expanded={open === form}
                                aria-label={`${verb} meter ${m.metering_point}, #${m.id}`}
                                onClick={() => onOpen(open === form ? null : form)}>
                          {verb}…
                        </button>
                      ))}
                    </div>
                  </td>
                </tr>
                {open === move && (
                  <tr><td colSpan={3}>
                    <MeterMove entities={entities} entity={entity} m={m} busy={busy}
                               sending={sending === move} error={error} onReload={onReload}
                               onCancel={() => onOpen(null)}
                               onMove={(to, reason) => onMove(m, to, reason)} />
                  </td></tr>
                )}
                {open === withdraw && (
                  <tr><td colSpan={3}>
                    <FinalForm title={`Withdraw meter ${m.metering_point} (#${m.id})`}
                               kept="withdrew" placeholder="e.g. registered twice"
                               start="Withdraw this meter…"
                               question={`Withdraw meter ${m.metering_point} (#${m.id})?`}
                               yes="Yes, withdraw it" doing="Withdrawing…" busy={busy}
                               sending={sending === withdraw} error={error}
                               notDone="Not withdrawn."
                               unknown={"this meter was withdrawn. Ask again to see. " +
                                 "Withdrawing it again is safe: a withdrawn meter is refused, " +
                                 "not changed."}
                               reload="Ask again what is in the way"
                               onSend={(reason) => onWithdraw(m, reason)}
                               onCancel={() => onOpen(null)} onReload={onReload}>
                      For a meter registered by mistake. No period expects it from then on, and
                      its history stays. <b>This is final: a withdrawn meter cannot be brought
                      back.</b> Move a meter that is real.
                    </FinalForm>
                  </td></tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table></div>
      {more > 0 && <p className="muted">{more.toLocaleString()} more are listed once these are
        moved or withdrawn.</p>}
    </div>
  );
}

function MeterMove({ entities, entity, m, busy, sending, error, onMove, onCancel, onReload }:
    { entities: Entities; entity: Entity; m: HeldMeter; busy: boolean; sending: boolean;
      error: any; onMove: (to: Target, reason: string) => void; onCancel: () => void;
      onReload: () => void }) {
  const backToOpener = useOpener();
  const [to, setTo] = useState<Target | null>(null);
  const [reason, setReason] = useState("");
  return (
    <div style={{ padding: "4px 0 10px" }}>
      <h3>Move meter {m.metering_point} (#{m.id})</h3>
      <div style={{ marginTop: 10 }}>
        <TargetSelect label="Register it for" entities={entities} except={entity.id} value={to}
                      busy={busy} onChange={setTo}>
          The hourly report changes for every period this meter's days touch.
        </TargetSelect>
      </div>
      <label className="field" style={{ marginTop: 12, maxWidth: 620 }}>Reason (required)
        <textarea value={reason} rows={2} disabled={busy}
                  placeholder="e.g. it is the main site's meter"
                  onChange={(e) => setReason(e.target.value)} />
        <span className="hint">Kept with who moved it and when, for your organisation to
          read.</span>
      </label>
      <div className="row" style={{ marginTop: 12 }}>
        <button disabled={busy || !to || !reason.trim()}
                onClick={() => to && onMove(to, reason.trim())}>
          {sending ? "Moving…" : "Move the meter"}
        </button>
        <button disabled={busy} onClick={() => { onCancel(); backToOpener(); }}>Cancel</button>
        {!(to && reason.trim()) && (
          <span className="muted">Choose where to, and give a reason, first.</span>)}
      </div>
      {error && (
        <RefusalNotice error={error} answers lead={error.status && error.status < 500 ? "Not moved."
          : "No answer from the server, so it is not known whether this meter was moved. " +
            "Ask again to see."}>
          <div style={{ marginTop: 8 }}>
            <button onClick={onReload} disabled={busy}>Ask again what is in the way</button>
          </div>
        </RefusalNotice>
      )}
    </div>
  );
}
