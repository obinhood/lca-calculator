import { useEffect, useState } from "react";
import { api, OwnCrosswalkView, Settings } from "../api";
import CrosswalkAddRows from "./CrosswalkAddRows";
import { SESSION_GONE } from "./Home";
import RefusalNotice from "./RefusalNotice";

const PAGE = 100;

/** A stored timestamp (UTC ISO-8601) to the minute; the full value is the title. */
export function When({ iso }: { iso: string | null }) {
  return iso ? <span title={iso}>{iso.slice(0, 16).replace("T", " ")} UTC</span> : <>—</>;
}

/** The actor exactly as the API records it: `user:<email>`, `token:<id>` or `org_key`. */
export function Actor({ actor }: { actor: string | null }) {
  return actor ? <code>{actor}</code> : <span className="muted">not recorded</span>;
}

// A preparer-supplied URL is only made a link when it is http(s): the API stores the
// string as given, and an href of any other scheme can run script on click.
function Url({ url }: { url: string | null }) {
  if (!url) return <>—</>;
  return /^https?:\/\//i.test(url)
    ? <a href={url} target="_blank" rel="noopener noreferrer">{url}</a> : <code>{url}</code>;
}

// One of this organisation's tables: what it is, who registered it, a page of its rows
// (oldest first, each naming who added it), and — for a credential that may write — the
// batch form. There is no edit or delete here because the API has none.
export default function CrosswalkTable({ settings, id, canWrite, flash, onBack, onReadOnly,
                                         onAuthError }:
    { settings: Settings; id: number; canWrite: boolean; flash?: string;
      onBack: () => void; onReadOnly: (why: string) => void;
      onAuthError: (why: string) => void }) {
  const [view, setView] = useState<OwnCrosswalkView | null>(null);
  const [offset, setOffset] = useState(0);
  const [err, setErr] = useState<any>(null);
  const [reload, setReload] = useState(0);
  const [showFlash, setShowFlash] = useState(true);   // "add its rows" goes stale once added

  useEffect(() => {
    setErr(null);
    api.ownCrosswalk(settings, id, PAGE, offset).then(setView).catch((e) => {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      else setErr(e);
    });
  }, [settings.apiKey, settings.baseUrl, id, offset, reload]);

  const xw = view?.crosswalk;
  const shownTo = view ? view.offset + view.mappings.length : 0;
  return (
    <>
      <div className="row" style={{ marginBottom: 12 }}>
        <button onClick={onBack}>← All tables</button>
      </div>
      {flash && showFlash && <div className="callout info" style={{ marginBottom: 16 }}>{flash}</div>}
      {err && <RefusalNotice error={err} lead="Could not load this table." />}

      {xw && view && (
        <div className="card">
          <div className="card-head">
            <h2>{xw.from_scheme} → {xw.to_scheme}</h2>
            <span className="badge brand">version {xw.table_version}</span>
          </div>
          <table>
            <tbody>
              <tr><td style={{ width: 170 }}><b>Source</b></td><td>{xw.source}</td></tr>
              <tr><td><b>Licence</b></td><td>{xw.licence || "—"}</td></tr>
              <tr><td><b>URL</b></td><td><Url url={xw.url} /></td></tr>
              <tr><td><b>Registered by</b></td><td><Actor actor={xw.actor} /></td></tr>
              <tr><td><b>Registered at</b></td><td><When iso={xw.created_at} /></td></tr>
              <tr><td><b>Rows</b></td><td>{view.total_matched.toLocaleString()}</td></tr>
            </tbody>
          </table>
          <p className="muted" style={{ marginTop: 10 }}>
            Visible to your organisation only. This version and its rows cannot be edited
            or deleted; to change a mapping, register a new version.
          </p>

          <h3 style={{ margin: "16px 0 6px" }}>Rows</h3>
          {view.total_matched === 0 ? (
            <p className="muted">No rows yet.{canWrite ? " Add them below." : ""}</p>
          ) : (
            <>
              <div className="row" style={{ marginBottom: 6 }}>
                <span className="muted">
                  Rows {(view.offset + 1).toLocaleString()}–{shownTo.toLocaleString()} of{" "}
                  {view.total_matched.toLocaleString()}, oldest first
                </span>
                <span style={{ flex: 1 }} />
                <button disabled={view.offset === 0}
                        onClick={() => setOffset(Math.max(0, view.offset - PAGE))}>Previous</button>
                <button disabled={!view.has_more}
                        onClick={() => view.next_offset != null && setOffset(view.next_offset)}>
                  Next
                </button>
              </div>
              <table>
                <thead>
                  <tr><th>From code</th><th>To code</th><th>Partial</th><th>Note</th>
                      <th>Added by</th><th>Added at</th></tr>
                </thead>
                <tbody>
                  {view.mappings.map((m) => (
                    <tr key={m.id}>
                      <td><code>{m.from_code}</code></td>
                      <td><code>{m.to_code}</code></td>
                      <td>{m.partial ? <span className="badge warn">partial</span>
                                     : <span className="muted">no</span>}</td>
                      <td>{m.note || <span className="muted">—</span>}</td>
                      <td><Actor actor={m.actor} /></td>
                      <td><When iso={m.created_at} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
        </div>
      )}

      {xw && canWrite && (
        <CrosswalkAddRows settings={settings} crosswalkId={xw.id} toScheme={xw.to_scheme}
                          onAdded={() => { setShowFlash(false); setReload((r) => r + 1); }}
                          onReadOnly={onReadOnly} onAuthError={onAuthError} />
      )}
    </>
  );
}
