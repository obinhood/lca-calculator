import { useState } from "react";
import { api, Settings } from "../api";
import { declaration, formOf } from "../entityFacts";
import EntityFields from "./EntityFields";
import RefusalNotice from "./RefusalNotice";

// Declare one operation inside the organisational boundary (POST /entities).
export default function EntityDeclare({ settings, onDeclared, onReadOnly }:
    { settings: Settings; onDeclared: (r: { id: number; name: string; note: string }) => void;
      onReadOnly: (why: string) => void }) {
  const [form, setForm] = useState(() => formOf(null));
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<any>(null);
  const ready = form.name.trim() && form.accounting_category;

  const submit = async () => {
    setBusy(true); setErr(null);
    try {
      const { params, json } = declaration(form);
      const r = await api.declareEntity(settings, params, json);
      setForm(formOf(null));
      onDeclared(r);
    } catch (e: any) {
      // A 401 is App's (api.ts hands it over before this runs): it signs out.
      if (e?.status === 403) onReadOnly(e.message);
      else setErr(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card">
      <h2>Declare an entity</h2>
      <p className="lead" style={{ marginTop: 6 }}>
        A subsidiary, joint venture, associate or lease whose emissions you may have to
        report. Leave blank what nobody has decided yet: it is stored as "not stated", not as
        "no".
      </p>
      <EntityFields form={form} onChange={setForm} disabled={busy} />
      <div className="row" style={{ marginTop: 14 }}>
        <button className="primary" onClick={submit} disabled={busy || !ready}>
          {busy ? "Declaring…" : "Declare entity"}
        </button>
        {!ready && <span className="muted">Give a name and choose a category.</span>}
      </div>
      {err && (
        <RefusalNotice error={err} answers lead={
          err.status && err.status < 500 ? "Not declared."
            : "No answer from the server, so it is not known whether this was declared. " +
              "Check the list first. Declaring it again is safe: a name in use is refused."} />
      )}
    </div>
  );
}
