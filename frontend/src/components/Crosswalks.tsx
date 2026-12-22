import { Fragment, useEffect, useState } from "react";
import { api, OwnCrosswalk, RegisterCrosswalkResult, Settings } from "../api";
import CrosswalkRegister, { FROM_SCHEME } from "./CrosswalkRegister";
import CrosswalkTable, { Actor, Retirement, When } from "./CrosswalkTable";
import { SESSION_GONE } from "./Home";
import RefusalNotice from "./RefusalNotice";

type Access = { mayWrite: boolean; why?: string };

// Which version an UNPINNED hop for each pair resolves against: the newest (highest id)
// version that is not retired, the rule `select_table` applies. null: every version of
// that pair is retired, so such a hop is unresolved; no platform table is substituted.
export function answering(tables: OwnCrosswalk[]): Map<string, OwnCrosswalk | null> {
  const by = new Map<string, OwnCrosswalk | null>();
  for (const t of tables) {
    const pair = `${t.from_scheme} → ${t.to_scheme}`;
    const cur = by.get(pair) ?? null;
    if (!by.has(pair)) by.set(pair, null);
    if (t.retired_at === null && (cur === null || t.id > cur.id)) by.set(pair, t);
  }
  return by;
}

// This organisation's OWN chart-of-accounts crosswalks (/crosswalks/own): its ledger codes
// mapped to UNSPSC, CPC, NAICS and the rest. Versions are add-only: this page registers
// them, adds rows and retires them, and never offers an edit or a delete.
//
// Write controls are shown only when GET /me says the credential may write. Should a
// write be refused 403 anyway, the page turns read-only then; a 401 signs out.
export default function Crosswalks({ settings, version, onAuthError }:
    { settings: Settings; version: number; onAuthError: (why: string) => void }) {
  const [tables, setTables] = useState<OwnCrosswalk[] | null>(null);
  const [err, setErr] = useState<any>(null);
  const [access, setAccess] = useState<Access | null>(null);   // null: still asking
  const [open, setOpen] = useState<{ id: number; flash?: string } | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    setAccess(null);
    api.me(settings).then((me) => setAccess(me.may_write ? { mayWrite: true } : {
      mayWrite: false,
      why: `Signed in as ${me.actor} (scope '${me.scopes}'` +
           (me.user ? `, role '${me.user.role}'` : "") + ").",
    })).catch((e) => {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      // Not known: show the controls and let the API's write gate decide.
      else setAccess({ mayWrite: true });
    });
  }, [settings.apiKey, settings.baseUrl]);

  useEffect(() => {
    setErr(null);
    api.allOwnCrosswalks(settings).then(setTables).catch((e) => {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      else setErr(e);
    });
  }, [settings.apiKey, settings.baseUrl, version, reload]);

  const readOnly = (why: string) => setAccess({ mayWrite: false, why });
  const canWrite = access?.mayWrite === true;

  const registered = (t: RegisterCrosswalkResult) => {
    setReload((r) => r + 1);
    const pair = `${t.from_scheme} → ${t.to_scheme}`;
    setOpen({ id: t.id, flash: t.registered
      ? `Registered ${pair} version ${t.table_version}. Add its rows below.`
      : `Your organisation already has ${pair} version ${t.table_version}, so nothing was ` +
        `registered and the table below is the one already stored. To record a different ` +
        `mapping, register a new version.` });
  };

  const readOnlyNotice = access && !access.mayWrite && (
    <div className="callout warn" style={{ marginBottom: 16 }}>
      <b>This credential is read-only.</b> You can view these tables, but registering,
      adding rows and retiring need a credential with write access.
      {access.why && <div className="muted" style={{ marginTop: 4 }}>{access.why}</div>}
    </div>
  );

  if (open) {
    return (
      <>
        {readOnlyNotice}
        <CrosswalkTable settings={settings} id={open.id} canWrite={canWrite} flash={open.flash}
                        onBack={() => { setOpen(null); setReload((r) => r + 1); }}
                        onReadOnly={readOnly} onAuthError={onAuthError} />
      </>
    );
  }

  const current = tables ? answering(tables) : new Map<string, OwnCrosswalk | null>();
  return (
    <>
      <div className="card">
        <h2>Your chart-of-accounts crosswalks</h2>
        <p className="lead" style={{ marginTop: 6 }}>
          Map your own ledger codes (such as GL 6100 "Office supplies") to a published
          classification such as UNSPSC, so a spend line's classification chain can start
          at your ledger. Every table maps from <code>{FROM_SCHEME}</code>, and only your
          organisation can see or use it.
        </p>
        <p className="lead" style={{ marginTop: 6 }}>
          Tables are add-only: a version and its rows cannot be edited or deleted. To change
          a mapping, register a new version and add the corrected rows to it. A version
          registered by mistake can be retired: it then answers no new lookup, but is kept,
          because runs already calculated name it.
        </p>
      </div>

      {readOnlyNotice}

      <div className="card">
        <div className="card-head">
          <h2>Registered tables</h2>
          <span className="spacer" />
          {tables && tables.length > 0 && (
            <span className="muted">{tables.length} version{tables.length === 1 ? "" : "s"},
              newest first</span>
          )}
        </div>
        {err && <RefusalNotice error={err} lead="Could not load your tables." />}
        {tables && tables.length === 0 && (
          <p className="muted">No tables yet.{canWrite ? " Register one below." : ""}</p>
        )}
        {current.size > 0 && (
          <div className={[...current.values()].includes(null) ? "callout warn" : "callout info"}
               style={{ marginBottom: 12 }}>
            <b>A declared chain that pins no version resolves against:</b>
            <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
              {[...current].map(([pair, t]) => (
                <li key={pair}>{pair}: {t
                  ? <>version <b>{t.table_version}</b>, the newest one not retired</>
                  : <>nothing. Every version is retired, so such a hop is unresolved; no
                      platform table is substituted. Register a new version.</>}</li>
              ))}
            </ul>
          </div>
        )}
        {tables && tables.length > 0 && (
          <table>
            <thead>
              <tr><th>Scheme pair</th><th>Version</th><th>Source</th>
                  <th>Registered by</th><th>Registered at</th><th></th></tr>
            </thead>
            <tbody>
              {tables.map((t) => (
                <Fragment key={t.id}>
                <tr>
                  <td>{t.from_scheme} → <b>{t.to_scheme}</b></td>
                  <td>
                    <span className="badge" style={{ whiteSpace: "nowrap" }}>{t.table_version}</span>
                    {current.get(`${t.from_scheme} → ${t.to_scheme}`)?.id === t.id && (
                      <> <span className="badge ok"
                               title="An unpinned hop for this pair resolves against this version">
                        current</span></>
                    )}
                    {t.retired_at && <> <span className="badge bad">Retired</span></>}
                  </td>
                  <td>{t.source}</td>
                  <td><Actor actor={t.actor} /></td>
                  <td><When iso={t.created_at} /></td>
                  <td><button onClick={() => setOpen({ id: t.id })}>Open</button></td>
                </tr>
                {t.retired_at && (
                  <tr><td colSpan={6} style={{ paddingTop: 0 }}><Retirement t={t} /></td></tr>
                )}
                </Fragment>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {canWrite && (
        <CrosswalkRegister settings={settings} onRegistered={registered}
                           onReadOnly={readOnly} onAuthError={onAuthError} />
      )}
    </>
  );
}
