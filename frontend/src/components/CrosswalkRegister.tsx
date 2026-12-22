import { useState } from "react";
import { api, RegisterCrosswalkResult, Settings } from "../api";
import { SESSION_GONE } from "./Home";
import RefusalNotice from "./RefusalNotice";

export const FROM_SCHEME = "CHART_OF_ACCOUNTS";

// The schemes POST /crosswalks/own accepts as to_scheme: `SCHEMES` in
// app/services/crosswalk.py, less CHART_OF_ACCOUNTS. No endpoint serves that list, so it
// is mirrored here. If the two ever drift, the server's refusal names the accepted set.
export const TO_SCHEMES: [string, string][] = [
  ["UNSPSC", "UN Standard Products and Services Code"],
  ["CPC", "UN Central Product Classification"],
  ["CPA", "EU Classification of Products by Activity"],
  ["ISIC", "UN International Standard Industrial Classification"],
  ["NAICS", "North American Industry Classification System"],
  ["NACE", "EU Statistical Classification of Economic Activities"],
  ["BEA", "US Bureau of Economic Analysis industry codes"],
  ["USEEIO", "US EPA environmentally-extended input-output sectors"],
];

// Register a new VERSION of this organisation's own table. There is no edit: a version,
// once registered, stays as it is, so the form says so before anything is sent.
export default function CrosswalkRegister({ settings, onRegistered, onReadOnly, onAuthError }:
    { settings: Settings; onRegistered: (t: RegisterCrosswalkResult) => void;
      onReadOnly: (why: string) => void; onAuthError: (why: string) => void }) {
  const [to, setTo] = useState("");
  const [source, setSource] = useState("");
  const [version, setVersion] = useState("");
  const [licence, setLicence] = useState("");
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<any>(null);

  const ready = to && source.trim() && version.trim();

  const submit = async () => {
    setBusy(true); setErr(null);
    try {
      const t = await api.registerOwnCrosswalk(settings, {
        to_scheme: to, source: source.trim(), table_version: version.trim(),
        licence: licence.trim() || undefined, url: url.trim() || undefined,
      });
      setSource(""); setVersion(""); setLicence(""); setUrl("");
      onRegistered(t);
    } catch (e: any) {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      else if (e?.status === 403) onReadOnly(e.message);
      else setErr(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card">
      <h2>Register a table version</h2>
      <div className="callout warn" style={{ marginTop: 10 }}>
        <b>A registered table cannot be edited or deleted, and neither can its rows.</b>{" "}
        To change a mapping later, register a new version of the table (for example
        {" "}<code>2025-02</code>) and add the corrected rows to it. A declared chain that does
        not pin a version uses the most recently registered version that is not retired;
        runs already calculated keep the table they froze.
      </div>

      <div className="row" style={{ marginTop: 14, alignItems: "flex-end", gap: 12 }}>
        <label className="field">From scheme
          <input value={FROM_SCHEME} readOnly disabled style={{ width: 200 }} />
          <span className="hint">Always your own chart of accounts</span>
        </label>
        <label className="field" style={{ minWidth: 280 }}>To scheme
          <select value={to} onChange={(e) => setTo(e.target.value)}>
            <option value="">Choose a scheme…</option>
            {TO_SCHEMES.map(([k, label]) => (
              <option key={k} value={k}>{k} — {label}</option>
            ))}
          </select>
          <span className="hint">The scheme your ledger codes map to</span>
        </label>
      </div>

      <div className="row" style={{ marginTop: 12, alignItems: "flex-start", gap: 12 }}>
        <label className="field" style={{ minWidth: 280 }}>Source (required)
          <input value={source} maxLength={200} placeholder="e.g. Finance team GL review"
                 onChange={(e) => setSource(e.target.value)} />
          <span className="hint">Who prepared this mapping</span>
        </label>
        <label className="field" style={{ width: 180 }}>Table version (required)
          <input value={version} maxLength={200} placeholder="e.g. 2025-01"
                 onChange={(e) => setVersion(e.target.value)} />
          <span className="hint">Unique per scheme pair</span>
        </label>
        <label className="field" style={{ width: 180 }}>Licence (optional)
          <input value={licence} maxLength={200} placeholder="e.g. internal"
                 onChange={(e) => setLicence(e.target.value)} />
        </label>
        <label className="field" style={{ minWidth: 260 }}>URL (optional)
          <input value={url} maxLength={2000} placeholder="https://…"
                 onChange={(e) => setUrl(e.target.value)} />
          <span className="hint">Where the mapping is documented</span>
        </label>
      </div>

      <div className="row" style={{ marginTop: 14 }}>
        <button className="primary" onClick={submit} disabled={!ready || busy}>
          {busy ? "Registering…" : "Register version"}
        </button>
        {!ready && <span className="muted">Choose a scheme and give a source and version.</span>}
      </div>

      {err && (
        <RefusalNotice error={err} omit={["crosswalk"]} lead={
          err.status && err.status < 500 ? "Not registered."
            // No answer: it may have been stored. Re-registering a version this
            // organisation has is idempotent, so trying again is safe.
            : "No answer from the server, so it is not known whether this was " +
              "registered. Check the list; registering the same version again is safe."} />
      )}
    </div>
  );
}
