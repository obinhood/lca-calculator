import { useEffect, useState } from "react";
import { api, Entity, ItemsPage, Settings } from "../api";
import RefusalNotice from "./RefusalNotice";

const PAGE = 1000;

/** Where activities are moved to: an entity, or null for the organisation itself. */
export type Target = { id: number | null; name: string };

// Move every activity attributed to an entity somewhere else (POST /activities/entity), so
// it can be withdrawn. Offered with the refusal that names them; the page sends the request.
export default function EntityMove({ settings, entity, count, busy, sending, error, onMove }:
    { settings: Settings; entity: Entity; count: number; busy: boolean; sending: boolean;
      error: any; onMove: (to: Target) => void }) {
  // null: not read, or the read failed. Never "there is no other entity".
  const [others, setOthers] = useState<ItemsPage<Entity> | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [to, setTo] = useState("");

  useEffect(() => {
    let live = true;
    api.entities(settings, PAGE, 0)
      .then((v) => { if (live) setOthers(v); })
      .catch((e) => { if (live) { setOthers(null); setLoadError(e.message); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl]);

  const targets = (others?.items ?? []).filter((e) => !e.withdrawn_at && e.id !== entity.id);
  const chosen: Target | undefined = to === "org"
    ? { id: null, name: "the organisation itself" } : targets.find((e) => String(e.id) === to);

  return (
    <div style={{ marginTop: 10 }}>
      <label className="field" style={{ maxWidth: 460 }}>
        Move {count === 1 ? "this activity" : `all ${count.toLocaleString()} activities`} to
        <select value={to} disabled={busy} onChange={(ev) => setTo(ev.target.value)}>
          <option value="">Choose…</option>
          <option value="org">The organisation itself</option>
          {targets.map((e) => <option key={e.id} value={e.id}>{e.name} (#{e.id})</option>)}
        </select>
        <span className="hint">
          What belongs to the organisation itself is counted in full; what belongs to an entity,
          at that entity's share.
          {loadError && ` Your other entities could not be loaded: ${loadError}`}
          {others && others.total_matched > others.items.length &&
            ` Only the newest ${others.items.length.toLocaleString()} entities are listed.`}
        </span>
      </label>
      <button style={{ marginTop: 8 }} disabled={busy || !chosen}
              onClick={() => chosen && onMove(chosen)}>
        {sending ? "Moving…" : "Move them"}
      </button>
      {error && (
        <RefusalNotice error={error} lead={error.status && error.status < 500 ? "Not moved."
          : "No answer from the server, so it is not known whether they were moved. " +
            "Moving them again is safe."} />
      )}
    </div>
  );
}
