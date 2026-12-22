import { useEffect, useState } from "react";
import { api, ItemsPage, OwnCrosswalk, RegisterCrosswalkResult, Settings,
         WriteAccess } from "../api";
import CrosswalkRegister, { FROM_SCHEME } from "./CrosswalkRegister";
import CrosswalkTable, { Actor, When } from "./CrosswalkTable";
import { SESSION_GONE } from "./Home";
import RefusalNotice from "./RefusalNotice";

const PAGE = 50;

// This organisation's OWN chart-of-accounts crosswalks (POST/GET /crosswalks/own): its
// ledger codes mapped to UNSPSC, CPC, NAICS and the rest. Each table version is add-only,
// so this page registers versions and adds rows, and never offers an edit or a delete.
//
// Write controls are shown only to a credential that may write. No endpoint reports a
// credential's scope or role, so `api.crosswalkWriteAccess` asks the write gate without
// writing; and should a write be refused 403 anyway, the page turns read-only then.
export default function Crosswalks({ settings, version, onAuthError }:
    { settings: Settings; version: number; onAuthError: (why: string) => void }) {
  const [list, setList] = useState<ItemsPage<OwnCrosswalk> | null>(null);
  const [offset, setOffset] = useState(0);
  const [err, setErr] = useState<any>(null);
  const [access, setAccess] = useState<WriteAccess | null>(null);   // null: still asking
  const [open, setOpen] = useState<{ id: number; flash?: string } | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    setAccess(null);
    api.crosswalkWriteAccess(settings).then(setAccess).catch((e) => {
      if (e?.status === 401) onAuthError(SESSION_GONE);
    });
  }, [settings.apiKey, settings.baseUrl]);

  useEffect(() => {
    setErr(null);
    api.ownCrosswalks(settings, PAGE, offset).then(setList).catch((e) => {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      else setErr(e);
    });
  }, [settings.apiKey, settings.baseUrl, version, offset, reload]);

  const readOnly = (why: string) => setAccess({ access: "read-only", why });
  const canWrite = access !== null && access.access !== "read-only";

  const registered = (t: RegisterCrosswalkResult) => {
    setReload((r) => r + 1);
    const pair = `${t.from_scheme} → ${t.to_scheme}`;
    setOpen({ id: t.id, flash: t.registered
      ? `Registered ${pair} version ${t.table_version}. Add its rows below.`
      : `Your organisation already has ${pair} version ${t.table_version}, so nothing was ` +
        `registered and the table below is the one already stored. To record a different ` +
        `mapping, register a new version.` });
  };

  const readOnlyNotice = access?.access === "read-only" && (
    <div className="callout warn" style={{ marginBottom: 16 }}>
      <b>This credential is read-only.</b> You can view these tables, but registering a
      version or adding rows needs a credential with write access.
      {access.why && <div className="muted" style={{ marginTop: 4 }}>{access.why}</div>}
    </div>
  );

  if (open) {
    return (
      <>
        {readOnlyNotice}
        <CrosswalkTable settings={settings} id={open.id} canWrite={canWrite} flash={open.flash}
                        onBack={() => setOpen(null)} onReadOnly={readOnly}
                        onAuthError={onAuthError} />
      </>
    );
  }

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
          a mapping, register a new version and add the corrected rows to it.
        </p>
      </div>

      {readOnlyNotice}

      <div className="card">
        <div className="card-head">
          <h2>Registered tables</h2>
          <span className="spacer" />
          {list && list.total_matched > 0 && (
            <span className="muted">
              {list.offset + 1}–{list.offset + list.items.length} of {list.total_matched},
              newest first
            </span>
          )}
        </div>
        {err && <RefusalNotice error={err} lead="Could not load your tables." />}
        {list && list.items.length === 0 && (
          <p className="muted">
            No tables yet.{canWrite ? " Register one below." : ""}
          </p>
        )}
        {list && list.items.length > 0 && (
          <table>
            <thead>
              <tr><th>Scheme pair</th><th>Version</th><th>Source</th>
                  <th>Registered by</th><th>Registered at</th><th></th></tr>
            </thead>
            <tbody>
              {list.items.map((t) => (
                <tr key={t.id}>
                  <td>{t.from_scheme} → <b>{t.to_scheme}</b></td>
                  <td><span className="badge" style={{ whiteSpace: "nowrap" }}>
                    {t.table_version}</span></td>
                  <td>{t.source}</td>
                  <td><Actor actor={t.actor} /></td>
                  <td><When iso={t.created_at} /></td>
                  <td><button onClick={() => setOpen({ id: t.id })}>Open</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {list && (list.offset > 0 || list.has_more) && (
          <div className="row" style={{ marginTop: 10 }}>
            <button disabled={list.offset === 0}
                    onClick={() => setOffset(Math.max(0, list.offset - PAGE))}>Previous</button>
            <button disabled={!list.has_more}
                    onClick={() => list.next_offset != null && setOffset(list.next_offset)}>
              Next
            </button>
          </div>
        )}
      </div>

      {canWrite && (
        <CrosswalkRegister settings={settings} onRegistered={registered}
                           onReadOnly={readOnly} onAuthError={onAuthError} />
      )}
    </>
  );
}
