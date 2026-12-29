import { CATEGORIES, EntityForm, FACTS } from "../entityFacts";

// The facts of one reporting entity as inputs, for declaring one and for correcting one. A
// blank input is "not stated". What a fact may hold is the server's to say, so nothing here
// limits it: a value it cannot store comes back as its refusal.
export default function EntityFields({ form, onChange, disabled }:
    { form: EntityForm; onChange: (form: EntityForm) => void; disabled: boolean }) {
  return (
    <fieldset disabled={disabled} style={{ border: "none", padding: 0, margin: "12px 0 0" }}>
      <div className="grid-2" style={{ gap: 12 }}>
        {FACTS.map(({ key, label, kind, hint }) => {
          const value = form[key];
          const set = (v: string) => onChange({ ...form, [key]: v });
          return (
            <label key={key} className="field">{label}
              {kind === "yesno" ? (
                <select value={value} onChange={(e) => set(e.target.value)}>
                  <option value="">Not stated</option>
                  <option value="yes">Yes</option>
                  <option value="no">No</option>
                </select>
              ) : kind === "category" ? (
                <select value={value} onChange={(e) => set(e.target.value)}>
                  <option value="">Choose a category…</option>
                  {/* A stored category this list does not hold is still the one shown. */}
                  {value && !CATEGORIES.some(([k]) => k === value) && (
                    <option value={value}>{value}</option>
                  )}
                  {CATEGORIES.map(([k, name]) => <option key={k} value={k}>{name}</option>)}
                </select>
              ) : kind === "long" ? (
                <textarea value={value} rows={2} onChange={(e) => set(e.target.value)} />
              ) : (
                // The share is text too: a number input reads "40%" as blank, which here
                // would mean "not stated".
                <input value={value} inputMode={kind === "percent" ? "decimal" : undefined}
                       onChange={(e) => set(e.target.value)} />
              )}
              {hint && <span className="hint">{hint}</span>}
            </label>
          );
        })}
      </div>
    </fieldset>
  );
}
