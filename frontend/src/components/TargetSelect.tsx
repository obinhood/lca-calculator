import { ReactNode, useEffect, useRef, useState } from "react";
import { api, Entity, ItemsPage, Settings } from "../api";
import { pointAt } from "./Said";

const PAGE = 1000;

/** Where a record is moved to: an entity, or null for the organisation itself. */
export type Target = { id: number | null; name: string };

type Read = { list: ItemsPage<Entity> | null; failed: string | null };
export type Entities = Read & { again: () => void };

/** The organisation's entities, withdrawn ones included. `list` is null while they are not
 *  read and when the read failed, which `failed` says: never "there is none". `again` asks
 *  for them once more. */
export function useEntities(settings: Settings): Entities {
  const [read, setRead] = useState<Read>({ list: null, failed: null });
  const [asked, setAsked] = useState(0);
  useEffect(() => {
    let live = true;
    setRead({ list: null, failed: null });
    api.entities(settings, PAGE, 0)
      .then((list) => { if (live) setRead({ list, failed: null }); })
      .catch((e) => { if (live) setRead({ list: null, failed: e.message }); });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, asked]);
  return { ...read, again: () => setAsked((n) => n + 1) };
}

/** What is not in a list of entities, said beside it: one that is not read yet, or could not
 *  be, is not an empty one, and a long one is not all of them. */
export function EntitiesNote({ entities: { list, failed, again } }: { entities: Entities }) {
  const note = useRef<HTMLSpanElement>(null);
  return (
    <span ref={note} tabIndex={-1}>
      {failed ? <> Your entities could not be loaded: {failed}{" "}
        <button type="button" className="link"
                onClick={() => { again(); pointAt(note.current); }}>Ask again</button></>
        : !list ? " Your entities are still being loaded."
        : list.total_matched > list.items.length &&
          ` Only the newest ${list.items.length.toLocaleString()} entities are listed.`}
    </span>
  );
}

/** The same inside the select, where its entities would be. */
export const NotListed = ({ entities: { list, failed } }: { entities: Entities }) => (list ? null
  : <option disabled>{failed ? "Your entities could not be loaded" : "Loading your entities…"}</option>);

/** An entity in words: by its name once that was read, else by its number, and always as an
 *  entity. A bare "#2" beside "#2 reversal of #1" reads as record 2. */
export function entityText({ list }: Entities, id: number): string {
  const e = list?.items.find((x) => x.id === id);
  return e ? `${e.name} (entity #${id})` : `entity #${id}`;
}

type Choice = { entities: Entities; except?: number | null; value: Target | null; busy: boolean;
                onChange: (to: Target | null) => void };

/** Where a record can go: the organisation itself, or an entity still in the boundary, other
 *  than where it is now (`except`; null is the organisation itself). */
export function TargetChoice({ entities, except, value, busy, onChange }: Choice) {
  const targets = (entities.list?.items ?? []).filter((e) => !e.withdrawn_at && e.id !== except);
  const choose = (v: string) => {
    const e = targets.find((x) => String(x.id) === v);
    onChange(v === "org" ? { id: null, name: "the organisation itself" }
      : e ? { id: e.id, name: e.name } : null);
  };
  return (
    <select disabled={busy} onChange={(ev) => choose(ev.target.value)}
            value={value === null ? "" : value.id === null ? "org" : String(value.id)}>
      <option value="">Choose…</option>
      {except !== null && <option value="org">The organisation itself</option>}
      {targets.map((e) => <option key={e.id} value={e.id}>{e.name} (#{e.id})</option>)}
      <NotListed entities={entities} />
    </select>
  );
}

// Choosing where a record goes, with its label and what to know about it (`children`).
export default function TargetSelect({ label, children, ...choice }:
    Choice & { label: string; children?: ReactNode }) {
  return (
    <div style={{ maxWidth: 460 }}>
      <label className="field">
        {label}
        <TargetChoice {...choice} />
        <span className="hint">{children}</span>
      </label>
      <div className="muted"><EntitiesNote entities={choice.entities} /></div>
    </div>
  );
}
