import { useState } from "react";
import { api, OwnCrosswalk, RetireCrosswalkResult, Settings } from "../api";
import { SESSION_GONE } from "./Home";
import RefusalNotice from "./RefusalNotice";

// Retire one version (POST /crosswalks/own/{id}/retire). The API requires a reason and
// records who retired it and when. There is no undo, so the action asks for the reason,
// says what retiring does, and then asks once more before anything is sent.
export default function CrosswalkRetire({ settings, table, onRetired, onReadOnly,
                                          onAuthError }:
    { settings: Settings; table: OwnCrosswalk;
      onRetired: (r: RetireCrosswalkResult) => void;
      onReadOnly: (why: string) => void; onAuthError: (why: string) => void }) {
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<any>(null);
  const pair = `${table.from_scheme} → ${table.to_scheme}`;
  const v = table.table_version;

  const submit = async () => {
    setBusy(true); setErr(null);
    try {
      onRetired(await api.retireOwnCrosswalk(settings, table.id, reason.trim()));
    } catch (e: any) {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      else if (e?.status === 403) onReadOnly(e.message);
      else { setErr(e); setConfirming(false); }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card">
      <h2>Retire this version</h2>
      <p className="lead" style={{ marginTop: 6 }}>
        Retiring withdraws version <b>{v}</b> from every new lookup. It is kept, not
        deleted, and cannot be reinstated.
      </p>
      <ul className="muted" style={{ margin: "6px 0 0", paddingLeft: 18 }}>
        <li>A declared chain that pins no version resolves against the newest {pair} version
          that is not retired. If none is left, such a hop is unresolved; no platform table
          is substituted.</li>
        <li>A chain pinned to version {v} is unresolved from then on, naming this
          retirement.</li>
        <li>Runs already calculated do not move: each frozen line keeps the table and rows it
          was calculated with.</li>
        <li>It takes no more rows. A retirement made by mistake is undone by registering a
          new version.</li>
      </ul>

      <label className="field" style={{ marginTop: 12 }}>Reason (required)
        <textarea value={reason} maxLength={2000} rows={2}
                  placeholder="e.g. loaded from the wrong ledger extract"
                  onChange={(e) => { setReason(e.target.value); setConfirming(false); }} />
        <span className="hint">Recorded with who retired it and when, for your organisation
          to read.</span>
      </label>

      {!confirming ? (
        <div className="row" style={{ marginTop: 12 }}>
          <button disabled={!reason.trim()} onClick={() => setConfirming(true)}>
            Retire this version…
          </button>
          {!reason.trim() && <span className="muted">Give a reason first.</span>}
        </div>
      ) : (
        <div className="callout warn" style={{ marginTop: 12 }}>
          <b>Retire {pair} version {v}?</b> This cannot be undone.
          <div className="row" style={{ marginTop: 10 }}>
            <button className="primary" onClick={submit} disabled={busy}
                    style={{ background: "var(--bad)", borderColor: "var(--bad)" }}>
              {busy ? "Retiring…" : `Yes, retire version ${v}`}
            </button>
            <button onClick={() => setConfirming(false)} disabled={busy}>Cancel</button>
          </div>
        </div>
      )}

      {err && (
        <RefusalNotice error={err} omit={["crosswalk"]} lead={
          err.status && err.status < 500 ? "Not retired."
            : "No answer from the server, so it is not known whether this was retired. " +
              "Reload the table; retiring it again is safe, as an already retired " +
              "version is reported, not changed."} />
      )}
    </div>
  );
}

/** What a retirement did: which version unpinned hops for the pair answer from now on,
 *  or why they are unresolved, and that frozen runs are unchanged. */
export function RetireOutcome({ r }: { r: RetireCrosswalkResult }) {
  const t = r.crosswalk;
  const pair = `${t.from_scheme} → ${t.to_scheme}`;
  const next = r.unpinned_hops_now_resolve_against;
  return (
    <div className="callout info" style={{ marginBottom: 16 }}>
      <b>{r.retired ? `Retired version ${t.table_version}.`
                    : `Version ${t.table_version} was already retired, so nothing changed.`}</b>
      <div style={{ marginTop: 6 }}>
        {next
          ? <>Unpinned {pair} hops now resolve against version <b>{next.table_version}</b>.</>
          : <>Unpinned {pair} hops are now unresolved: {r.unpinned_hops_now_unresolved_because}</>}
      </div>
      <div style={{ marginTop: 6 }}>Runs already calculated: {r.frozen_runs}.</div>
    </div>
  );
}
