import { useEffect, useRef, useState } from "react";
import { Access, api, Page, readOnly, Settings } from "../api";
import { ReadOnlyNote } from "./RefusalNotice";

// The review gate's human half: approve the resolver's suggestion or override
// with an explicitly chosen factor. Unreviewed rows stay OUT of totals.
export default function Review({ settings, version, onChanged, access }:
    { settings: Settings; version: number; onChanged: () => void; access: Access | null }) {
  const ro = readOnly(access);
  const [queue, setQueue] = useState<any[]>([]);
  const [page, setPage] = useState<Page | null>(null);
  // `loaded`: the latest read of the queue answered. Before that, and after a read that
  // failed, the page knows nothing about the queue, so it says nothing about emptiness:
  // an empty `queue` is also what a 5xx, a network failure or a pending read leaves.
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [factors, setFactors] = useState<any[]>([]);
  const [factorQuery, setFactorQuery] = useState("");
  const [overrideSel, setOverrideSel] = useState<Record<number, number>>({});
  const [error, setError] = useState<string | null>(null);
  // Only the newest ask may answer: a refetch after an approval, or the factor search as
  // the user types, can be overtaken by the next one.
  const queueAsk = useRef(0);
  const factorAsk = useRef(0);
  // One decision at a time. Two out at once (approve one row, then another before the
  // first answered) could answer in either order, and the older one's answer replaced
  // the newer one's: the second refusal was lost under the first's.
  const acting = useRef(false);
  const [isActing, setActing] = useState(false);

  // Both of these are ENVELOPES now — { activities, page } and { factors, page }. The
  // rows have to be taken out of them; handing the envelope itself to a state hook
  // typed as an array is what blanked this screen, and the api types now make that a
  // compile error rather than a TypeError in the browser.
  const refresh = () => {
    const q = ++queueAsk.current;
    api.reviewQueue(settings)
      .then((d) => {
        if (q !== queueAsk.current) return;
        setQueue(d.activities); setPage(d.page); setLoadError(null); setLoaded(true);
      })
      .catch((e) => {
        if (q !== queueAsk.current) return;
        setQueue([]); setPage(null); setLoaded(false); setLoadError(e.message);
      });
    const f = ++factorAsk.current;
    api.factors(settings, { q: factorQuery })
      .then((d) => { if (f === factorAsk.current) setFactors(d.factors); }).catch(() => {});
  };
  useEffect(() => {
    refresh();
    // Unmounting (or a new credential) retires every ask still out.
    return () => { queueAsk.current++; factorAsk.current++; };
  }, [settings.apiKey, settings.baseUrl, version, factorQuery]);

  const act = async (fn: () => Promise<any>) => {
    if (acting.current) return;
    acting.current = true; setActing(true); setError(null);
    try { await fn(); refresh(); onChanged(); } catch (e: any) { setError(e.message); }
    finally { acting.current = false; setActing(false); }
  };

  return (
    <div className="panel">
      <h2>Mapping review queue</h2>
      {ro && loaded && queue.length > 0 && (
        <ReadOnlyNote access={ro} cannot={"You can see what awaits review, but approving or " +
          "overriding a match needs a credential with write access."} />
      )}
      {error && <p className="bad">{error}</p>}
      {loaded && page && page.has_more && (
        <p className="muted">
          Showing {page.returned} of {page.total_matched} activities awaiting review.{" "}
          {ro ? `The other ${page.total_matched - page.returned} are at offset ${page.next_offset}.`
            : `Clearing this page does not empty the queue — the next `
              + `${page.total_matched - page.returned} are at offset ${page.next_offset}.`}
        </p>
      )}
      {loadError ? (
        <p className="bad">Could not load the review queue: {loadError}</p>
      ) : !loaded ? (
        <p className="muted">Loading…</p>
      ) : page?.total_matched === 0 ? (
        <p className="ok">Queue is empty — every mapped activity was an exact match or human-reviewed.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Activity</th><th>Qty</th><th>Suggestion</th>
              <th>Basis / confidence</th>{!ro && <th>Decision</th>}
            </tr>
          </thead>
          <tbody>
            {queue.map((q) => {
              const sf = q.suggested_factor;
              return (
                <tr key={q.activity_id}>
                  <td>
                    #{q.activity_id} {q.date}<br />
                    <b>{q.category}</b>{q.subcategory ? `/${q.subcategory}` : ""} ({q.geo})
                    <div className="muted">{q.description}</div>
                  </td>
                  <td>{q.quantity} {q.unit}</td>
                  <td>
                    {sf ? (
                      <>
                        {sf.category}{sf.subcategory ? `/${sf.subcategory}` : ""} [{sf.geography}]<br />
                        <span className="muted">{sf.value} kgCO₂e/{sf.unit} · {sf.source} v{sf.version}</span>
                      </>
                    ) : <span className="muted">none</span>}
                  </td>
                  <td>
                    {q.mapping_basis}<br />
                    <span className="muted">confidence {q.mapping_confidence}</span>
                  </td>
                  {!ro && <td>
                    <div className="row">
                      <button className="primary" disabled={isActing || !sf}
                              onClick={() => act(() => api.approve(settings, q.activity_id))}>
                        Approve
                      </button>
                      <input className="factor-search" value={factorQuery}
                             placeholder="search factors…"
                             onChange={(e) => setFactorQuery(e.target.value)} />
                      <select value={overrideSel[q.activity_id] || ""}
                              onChange={(e) => setOverrideSel({ ...overrideSel, [q.activity_id]: Number(e.target.value) })}>
                        <option value="">override with…</option>
                        {factors.map((f) => (
                          <option key={f.id} value={f.id}>
                            {f.cat}{f.subcat ? `/${f.subcat}` : ""} [{f.geo}] {f.value}/{f.unit}
                          </option>
                        ))}
                      </select>
                      <button disabled={isActing || !overrideSel[q.activity_id]}
                              onClick={() => act(() => api.override(settings, q.activity_id, overrideSel[q.activity_id]))}>
                        Override
                      </button>
                    </div>
                  </td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </div>
  );
}
