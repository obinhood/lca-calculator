import { useEffect, useState } from "react";
import { api, OwnCrosswalk, OwnCrosswalkView, RetireCrosswalkResult, Settings } from "../api";
import CrosswalkAddRows from "./CrosswalkAddRows";
import CrosswalkRetire, { RetireOutcome } from "./CrosswalkRetire";
import Day from "./Day";
import RefusalNotice from "./RefusalNotice";

const PAGE = 100;

/** A stored timestamp (UTC ISO-8601) to the minute; the full value is the title. */
export function When({ iso }: { iso: string | null }) {
  return iso ? <span title={iso}><Day iso={iso.slice(0, 10)} /> {iso.slice(11, 16)} UTC</span> : <>—</>;
}

/** The actor exactly as the API records it: `user:<email>`, `token:<id>` or `org_key`. */
export function Actor({ actor }: { actor: string | null }) {
  return actor ? <code>{actor}</code> : <span className="muted">not recorded</span>;
}

/** When, by whom and why a version was retired; nothing for a live one. */
export function Retirement({ t }: { t: OwnCrosswalk }) {
  if (!t.retired_at) return null;
  return (
    <div className="muted" style={{ marginTop: 4 }}>
      Retired <When iso={t.retired_at} /> by <Actor actor={t.retired_actor} />:{" "}
      {t.retirement_reason}
    </div>
  );
}

// A preparer-supplied URL is only made a link when it is http(s): the API stores the
// string as given, and an href of any other scheme can run script on click.
function Url({ url }: { url: string | null }) {
  if (!url) return <>—</>;
  return /^https?:\/\//i.test(url)
    ? <a href={url} target="_blank" rel="noopener noreferrer">{url}</a> : <code>{url}</code>;
}

// One of this organisation's tables: what it is, who registered it, a page of its rows
// (oldest first, each naming who added it), and, for a credential that may write and a
// version not retired, the batch form and the retire action. There is no edit or delete
// here because the API has none.
export default function CrosswalkTable({ settings, id, canWrite, flash, onBack, onReadOnly }:
    { settings: Settings; id: number; canWrite: boolean; flash?: string;
      onBack: () => void; onReadOnly: (why: string) => void }) {
  const [view, setView] = useState<OwnCrosswalkView | null>(null);
  const [offset, setOffset] = useState(0);
  const [err, setErr] = useState<any>(null);
  const [reload, setReload] = useState(0);
  const [showFlash, setShowFlash] = useState(true);   // "add its rows" goes stale once added
  const [retired, setRetired] = useState<RetireCrosswalkResult | null>(null);

  // Paging and a reload change `offset`/`reload` while this is mounted, so only the
  // newest ask may set the page: an older one answering late would show the wrong rows
  // under the newer page's numbers. A 401 is App's (it signs out).
  useEffect(() => {
    let live = true;
    setErr(null);
    api.ownCrosswalk(settings, id, PAGE, offset)
      .then((v) => { if (live) setView(v); })
      .catch((e) => { if (live) setErr(e); });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, id, offset, reload]);

  const xw = view?.crosswalk;
  const shownTo = view ? view.offset + view.mappings.length : 0;
  return (
    <>
      <div className="row" style={{ marginBottom: 12 }}>
        <button onClick={onBack}>← All tables</button>
      </div>
      {flash && showFlash && <div className="callout info" style={{ marginBottom: 16 }}>{flash}</div>}
      {retired && <RetireOutcome r={retired} />}
      {err && <RefusalNotice error={err} lead="Could not load this table." />}

      {xw && view && (
        <div className="card">
          <div className="card-head">
            <h2>{xw.from_scheme} → {xw.to_scheme}</h2>
            <span className="badge brand">version {xw.table_version}</span>
            {xw.retired_at && <span className="badge bad">Retired</span>}
          </div>
          {xw.retired_at && (
            <div className="callout bad" style={{ marginBottom: 12 }}>
              <b>This version is retired.</b> It answers no new lookup and takes no more
              rows (the API refuses them with 409), so there is nothing to add here: add rows
              to a live version, or register a new one. Runs already calculated keep it.
              <Retirement t={xw} />
            </div>
          )}
          <div className="scrolls"><table>
            <tbody>
              <tr><td style={{ width: 170 }}><b>Source</b></td><td>{xw.source}</td></tr>
              <tr><td><b>Licence</b></td><td>{xw.licence || "—"}</td></tr>
              <tr><td><b>URL</b></td><td><Url url={xw.url} /></td></tr>
              <tr><td><b>Registered by</b></td><td><Actor actor={xw.actor} /></td></tr>
              <tr><td><b>Registered at</b></td><td><When iso={xw.created_at} /></td></tr>
              <tr><td><b>Rows</b></td><td>{view.total_matched.toLocaleString()}</td></tr>
            </tbody>
          </table></div>
          <p className="muted" style={{ marginTop: 10 }}>
            Visible to your organisation only. This version and its rows cannot be edited
            or deleted; to change a mapping, register a new version.
          </p>

          <h3 style={{ margin: "16px 0 6px" }}>Rows</h3>
          {view.total_matched === 0 ? (
            <p className="muted">
              No rows yet.{canWrite && !xw.retired_at ? " Add them below." : ""}
            </p>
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
              <div className="scrolls"><table>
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
              </table></div>
            </>
          )}
        </div>
      )}

      {xw && canWrite && !xw.retired_at && (
        <>
          <CrosswalkAddRows settings={settings} crosswalkId={xw.id} toScheme={xw.to_scheme}
                            onAdded={() => { setShowFlash(false); setReload((r) => r + 1); }}
                            onReadOnly={onReadOnly} />
          <CrosswalkRetire settings={settings} table={xw} onReadOnly={onReadOnly}
                           onRetired={(r) => {
                             setRetired(r); setShowFlash(false); setReload((n) => n + 1);
                             window.scrollTo(0, 0);
                           }} />
        </>
      )}
    </>
  );
}
