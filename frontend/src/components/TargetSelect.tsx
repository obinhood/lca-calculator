import { ReactNode, useEffect, useState } from "react";
import { api, Entity, ItemsPage, Settings } from "../api";

const PAGE = 1000;

/** Where a record is moved to: an entity, or null for the organisation itself. */
export type Target = { id: number | null; name: string };

export type Entities = { list: ItemsPage<Entity> | null; failed: string | null };

/** The organisation's entities, withdrawn ones included. `list` is null while they are not
 *  read and when the read failed, which `failed` says: never "there is none". */
export function useEntities(settings: Settings): Entities {
  const [read, setRead] = useState<Entities>({ list: null, failed: null });
  useEffect(() => {
    let live = true;
    setRead({ list: null, failed: null });
    api.entities(settings, PAGE, 0)
      .then((list) => { if (live) setRead({ list, failed: null }); })
      .catch((e) => { if (live) setRead({ list: null, failed: e.message }); });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl]);
  return read;
}

/** What is not in a list of entities, said beside it: a list that failed is not an empty one,
 *  and a long one is not all of them. */
export function EntitiesNote({ entities: { list, failed } }: { entities: Entities }) {
  return (
    <>
      {failed && ` Your entities could not be loaded: ${failed}`}
      {list && list.total_matched > list.items.length &&
        ` Only the newest ${list.items.length.toLocaleString()} entities are listed.`}
    </>
  );
}

/** An entity in words: by its name once that was read, else by its number, and always as an
 *  entity. A bare "#2" beside "#2 reversal of #1" reads as record 2. */
export function entityText({ list }: Entities, id: number): string {
  const e = list?.items.find((x) => x.id === id);
  return e ? `${e.name} (entity #${id})` : `entity #${id}`;
}

// Choosing where a record goes: the organisation itself, or an entity still in the boundary
// other than the one it is being taken from (`except`).
export default function TargetSelect({ label, entities, except, value, busy, onChange, children }:
    { label: string; entities: Entities; except: number | null; value: Target | null;
      busy: boolean; onChange: (to: Target | null) => void; children?: ReactNode }) {
  const targets = (entities.list?.items ?? []).filter((e) => !e.withdrawn_at && e.id !== except);
  const choose = (v: string) => {
    const e = targets.find((x) => String(x.id) === v);
    onChange(v === "org" ? { id: null, name: "the organisation itself" }
      : e ? { id: e.id, name: e.name } : null);
  };
  return (
    <label className="field" style={{ maxWidth: 460 }}>
      {label}
      <select disabled={busy} onChange={(ev) => choose(ev.target.value)}
              value={value === null ? "" : value.id === null ? "org" : String(value.id)}>
        <option value="">Choose…</option>
        <option value="org">The organisation itself</option>
        {targets.map((e) => <option key={e.id} value={e.id}>{e.name} (#{e.id})</option>)}
      </select>
      <span className="hint">{children}<EntitiesNote entities={entities} /></span>
    </label>
  );
}
