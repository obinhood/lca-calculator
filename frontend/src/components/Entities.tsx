import { useEffect, useState } from "react";
import { Access, api, Entity, ItemsPage, Settings } from "../api";
import type { Page } from "../App";
import { factLabel, factText, FactKey, NOT_STATED } from "../entityFacts";
import EntityDeclare from "./EntityDeclare";
import EntityView, { Withdrawal } from "./EntityView";
import Pager from "./Pager";
import { useScrollUp } from "./useScrollUp";
import WriteAccessNote, { useWriteAccess } from "./WriteAccess";

const PAGE = 100;
// The facts that decide how much of an entity's emissions a run counts.
const SHOWN: FactKey[] = ["accounting_category", "equity_share_pct", "financial_control",
                          "joint_financial_control", "operational_control"];

// The operations this organisation reports for (GET /entities), newest first. An entity is
// opened to read its history, correct it or withdraw it; none is ever deleted.
//
// App mounts this afresh for each credential, so nothing one credential read, and no form it
// opened, is ever shown under another.
export default function Entities({ settings, version, access, meError, onRecheck, go }:
    { settings: Settings; version: number; access: Access | null; meError: string | null;
      onRecheck: () => void; go: (p: Page) => void }) {
  const { shown, canWrite, setRefused } = useWriteAccess(access);
  // null: not read, or the read failed. Never an empty list.
  const [view, setView] = useState<ItemsPage<Entity> | null>(null);
  const [offset, setOffset] = useState(0);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [open, setOpen] = useState<number | null>(null);
  const [declaring, setDeclaring] = useState(false);
  const scrollUp = useScrollUp();
  const [declared, setDeclared] = useState<{ name: string; note: string } | null>(null);

  // Paging and a declaration ask again while this is mounted: only the newest answer may
  // set the list.
  useEffect(() => {
    let live = true;
    setLoadError(null);
    api.entities(settings, PAGE, offset)
      .then((v) => { if (live) setView(v); })
      .catch((e) => { if (live) { setView(null); setLoadError(e.message); } });
    return () => { live = false; };
  }, [settings.apiKey, settings.baseUrl, version, offset, reload]);

  const again = () => setReload((n) => n + 1);
  const note = (
    <WriteAccessNote shown={shown} meError={meError} onRecheck={onRecheck}
                     cannot="You can see every entity and its history, but declaring, correcting and withdrawing one need a credential with write access."
                     actions="Declaring, correcting and withdrawing an entity are offered" />
  );

  if (open !== null) {
    return (
      <>
        {note}
        <EntityView key={open} settings={settings} id={open} canWrite={canWrite} go={go}
                    onReadOnly={setRefused}
                    onBack={() => { setOpen(null); setDeclared(null); again(); }} />
      </>
    );
  }

  return (
    <>
      {note}
      {declared && (
        <div className="callout info" role="status" style={{ marginBottom: 16 }}>
          <b>Declared {declared.name}.</b> {declared.note}
        </div>
      )}

      <div className="card">
        <div className="card-head">
          <h2>Your reporting entities</h2>
          <span className="spacer" />
          {canWrite && (
            <button aria-expanded={declaring} onClick={() => setDeclaring(!declaring)}>
              {declaring ? "Close the form" : "Declare an entity"}
            </button>
          )}
        </div>
        <p className="lead" style={{ margin: "0 0 12px" }}>
          Your share of each operation, and who controls it, decide how much of its emissions
          your reports count. "{NOT_STATED}" means nobody has said, not "no".
        </p>

        {loadError ? (
          <p className="bad">Could not load your entities: {loadError}{" "}
            <button onClick={again}>Try again</button></p>
        ) : view === null ? (
          <p className="muted">Loading…</p>
        ) : view.total_matched === 0 ? (
          <p className="muted">No entities declared.</p>
        ) : (
          <>
            <Pager view={view} what="Entities" size={PAGE} asked={offset} onOffset={setOffset} />
            <table>
              <thead>
                <tr><th>Entity</th>{SHOWN.map((k) => <th key={k}>{factLabel(k)}</th>)}<th></th></tr>
              </thead>
              <tbody>
                {view.items.map((e) => (
                  <tr key={e.id}>
                    <td>
                      <b>{e.name}</b>{" "}
                      {e.withdrawn_at && <span className="badge bad">Withdrawn</span>}
                      <div className="muted">#{e.id}{e.entity_ref && ` · ${e.entity_ref}`}</div>
                      <Withdrawal e={e} />
                    </td>
                    {SHOWN.map((k) => {
                      const said = factText(k, e[k]);
                      return <td key={k} className={said === NOT_STATED ? "muted" : undefined}>{said}</td>;
                    })}
                    <td><button aria-label={`Open ${e.name}, entity #${e.id}`}
                                onClick={() => { setDeclared(null); setOpen(e.id); }}>Open</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}
      </div>

      {canWrite && declaring && (
        <EntityDeclare settings={settings} onReadOnly={setRefused}
                       onDeclared={(r) => {
                         setDeclared(r); setDeclaring(false); setOffset(0); again();
                         scrollUp();
                       }} />
      )}
    </>
  );
}
