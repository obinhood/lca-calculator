import { useState } from "react";
import { Entity, EntityFields as Fields } from "../api";
import { changedFacts, FactKey, factLabel, factText, formOf } from "../entityFacts";
import EntityFields from "./EntityFields";
import RefusalNotice from "./RefusalNotice";

// Correct what an entity states (POST /entities/{id}/correct). The form starts from what is
// stored and sends only the facts that were changed, listed before anything is sent. The
// page sends the request: it allows one action at a time.
export default function EntityCorrect({ entity, busy, sending, error, onCorrect, onReload }:
    { entity: Entity; busy: boolean; sending: boolean; error: any;
      onCorrect: (fields: Fields, reason: string) => void; onReload: () => void }) {
  const [form, setForm] = useState(() => formOf(entity));
  const [reason, setReason] = useState("");
  const fields = changedFacts(entity, form);
  const changed = Object.keys(fields) as FactKey[];

  return (
    <div className="card">
      <h2>Correct this entity</h2>
      <p className="lead" style={{ marginTop: 6 }}>
        Change what is wrong and say why. Clear a field to make it "not stated". Runs already
        calculated do not change, and every correction is kept in the history above.
      </p>
      <EntityFields form={form} onChange={setForm} disabled={busy} />

      <label className="field" style={{ marginTop: 12, maxWidth: 620 }}>
        Reason for the correction (required)
        <textarea value={reason} rows={2} disabled={busy}
                  placeholder="e.g. the share was 30%, not 40%: the 2024 sale was missed"
                  onChange={(e) => setReason(e.target.value)} />
        <span className="hint">Kept with who corrected it and when, for your organisation to
          read.</span>
      </label>

      {changed.length > 0 && (
        <div className="callout" style={{ marginTop: 12 }}>
          <b>You are changing:</b>
          <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
            {changed.map((k) => (
              <li key={k}>{factLabel(k)}: {factText(k, entity[k])} → <b>{factText(k, fields[k])}</b></li>
            ))}
          </ul>
        </div>
      )}

      <div className="row" style={{ marginTop: 12 }}>
        <button className="primary" disabled={busy || !changed.length || !reason.trim()}
                onClick={() => onCorrect(fields, reason.trim())}>
          {sending ? "Correcting…" : "Correct entity"}
        </button>
        {!changed.length ? <span className="muted">Nothing is changed yet.</span>
          : !reason.trim() && <span className="muted">Give a reason first.</span>}
      </div>

      {error && (
        <RefusalNotice error={error} answers lead={
          error.status && error.status < 500 ? "Not corrected."
            : "No answer from the server, so it is not known whether this was corrected. " +
              "Reload the entity to see."}>
          <div style={{ marginTop: 8 }}>
            <button onClick={onReload}>Reload the entity</button>
          </div>
        </RefusalNotice>
      )}
    </div>
  );
}
