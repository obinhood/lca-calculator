import { useEffect, useState } from "react";
import { FilterForm, MATCHES } from "../activityFilter";
import { EntitiesNote, Entities, NotListed } from "./TargetSelect";

// Which rows the Activities page shows. Nothing is asked for until "Show these rows", so a
// date half typed is never read as no date: the browser holds the form back over it.
export default function ActivityFilters({ entities, shown, busy, onShow, onEvery }:
    { entities: Entities; shown: FilterForm; busy: boolean; onShow: (f: FilterForm) => void;
      onEvery: () => void }) {
  const [form, setForm] = useState<FilterForm>(shown);
  // The page can show every row again by itself: the form then says so too.
  useEffect(() => setForm(shown), [shown]);
  const set = (k: keyof FilterForm) => (e: { target: { value: string } }) =>
    setForm({ ...form, [k]: e.target.value });
  const filtered = Object.values(shown).some((v) => v !== "");
  return (
    <form className="activity-filters" aria-label="Which rows to show"
          onSubmit={(e) => { e.preventDefault(); onShow(form); }}>
      <label className="field">Belongs to
        <select value={form.whose} onChange={set("whose")}>
          <option value="">Anyone</option>
          <option value="org">The organisation itself</option>
          {(entities.list?.items ?? []).map((e) => (
            <option key={e.id} value={e.id}>
              {e.name} (#{e.id}){e.withdrawn_at ? ", withdrawn" : ""}
            </option>
          ))}
          <NotListed entities={entities} />
        </select>
      </label>
      <label className="field">Category
        <input value={form.category} placeholder="e.g. electricity" onChange={set("category")} />
      </label>
      <label className="field">Source file, its whole name
        <input value={form.source_file} placeholder="e.g. january.csv"
               onChange={set("source_file")} />
      </label>
      <label className="field">Factor match
        <select value={form.mapping_status} onChange={set("mapping_status")}>
          <option value="">Any</option>
          {MATCHES.map(([k, label]) => <option key={k} value={k}>{label}</option>)}
        </select>
      </label>
      <label className="field">From
        <input type="date" value={form.date_from} onChange={set("date_from")} />
      </label>
      <label className="field">To
        <input type="date" value={form.date_to} onChange={set("date_to")} />
      </label>
      <p className="muted">
        <EntitiesNote entities={entities} />{" "}
        Dates choose rows as a reporting period does: a row that states the days it covers is
        shown if any of them is among these, and a row with no readable date always is.
      </p>
      <div className="row">
        <button className="primary" type="submit" disabled={busy}>Show these rows</button>
        {filtered && (
          <button type="button" disabled={busy} onClick={onEvery}>Show every row</button>
        )}
      </div>
    </form>
  );
}
