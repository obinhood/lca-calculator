import { useEffect, useState } from "react";
import { Activity, VoidActivityResult } from "../api";
import type { Page } from "../App";
import { activityLine } from "../activityText";
import RefusalNotice from "./RefusalNotice";

// Void one activity (POST /activities/{id}/void). The API requires a reason and records who
// voided it and when. There is no undo, so the form says what voiding does and asks once
// more before anything is sent. The page sends the request: it allows one at a time.
export default function ActivityVoid({ activity, busy, error, onVoid, onCancel, onReload }:
    { activity: Activity; busy: boolean; error: any; onVoid: (reason: string) => void;
      onCancel: () => void; onReload: () => void }) {
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const what = activityLine(activity);
  // A refusal answers the question: voiding again starts from the reason.
  useEffect(() => { if (error) setConfirming(false); }, [error]);

  return (
    <div style={{ padding: "4px 0 10px" }}>
      <h3>Void activity #{activity.id}</h3>
      <p className="lead" style={{ margin: "6px 0 0" }}>
        A voided row stays in this list, and no new calculation counts it. <b>This is final:
        a void cannot be undone.</b> To correct the row, void it, then upload the right one.
      </p>
      <label className="field" style={{ marginTop: 12, maxWidth: 620 }}>Reason (required)
        <textarea value={reason} rows={2} autoFocus disabled={busy}
                  placeholder="e.g. typed 100,000 kWh for 10,000"
                  onChange={(e) => { setReason(e.target.value); setConfirming(false); }} />
        <span className="hint">Kept with who voided it and when, for your organisation to
          read.</span>
      </label>

      {!confirming ? (
        <div className="row" style={{ marginTop: 12 }}>
          <button disabled={busy || !reason.trim()} onClick={() => setConfirming(true)}>
            Void this row…
          </button>
          <button disabled={busy} onClick={onCancel}>Cancel</button>
          {!reason.trim() && <span className="muted">Give a reason first.</span>}
        </div>
      ) : (
        <div className="callout warn" style={{ marginTop: 12 }}>
          <b>Void activity #{activity.id}{what && ` (${what})`}?</b> This cannot be undone.
          <div className="row" style={{ marginTop: 10 }}>
            <button className="primary" onClick={() => onVoid(reason.trim())} disabled={busy}
                    style={{ background: "var(--bad)", borderColor: "var(--bad)" }}>
              {busy ? "Voiding…" : `Yes, void #${activity.id}`}
            </button>
            <button onClick={() => setConfirming(false)} disabled={busy} autoFocus>
              Keep it
            </button>
          </div>
        </div>
      )}

      {error && (
        <RefusalNotice error={error} omit={["voided_at"]} lead={
          error.status && error.status < 500 ? "Not voided."
            : "No answer from the server, so it is not known whether this row was voided. " +
              "Reload the list to see. Voiding it again is safe: a voided row is refused, " +
              "not changed."}>
          <div style={{ marginTop: 8 }}>
            <button onClick={onReload}>Reload the list</button>
          </div>
        </RefusalNotice>
      )}
    </div>
  );
}

const ids = (list: number[]) => list.map((i) => `#${i}`).join(", ");

/** What a void did: which runs are out of date now, and what is left to do. Kept until the
 *  next void or until it is dismissed. */
export function VoidOutcome({ r, go, onDismiss }:
    { r: VoidActivityResult; go: (p: Page) => void; onDismiss: () => void }) {
  const what = activityLine(r.activity);
  const runs = r.runs_that_froze_it;
  return (
    <div className="callout info" role="status" style={{ marginBottom: 16 }}>
      <b>Voided activity #{r.activity.id}{what && ` (${what})`}.</b>
      <div style={{ marginTop: 6 }}>
        {runs.length > 0
          ? <><b>Out of date now: run{runs.length === 1 ? "" : "s"} {ids(runs)}.</b> The
              figures in {runs.length === 1 ? "it" : "them"} still count this row. Calculate
              again to leave it out.</>
          : <>No run has a figure from this row.</>}{" "}
        A run that listed the row as unmatched is out of date too, and is not named here.
      </div>
      {r.findings_superseded.length > 0 && (
        <div style={{ marginTop: 6 }}>
          Screening finding{r.findings_superseded.length === 1 ? "" : "s"} closed with
          it: {ids(r.findings_superseded)}.
        </div>
      )}
      <div style={{ marginTop: 6 }}>
        To correct the row, upload the right one in a file of its own. The other rows of the
        file this one came in still count, so uploading that file again would count them twice.
      </div>
      <div className="row" style={{ marginTop: 10 }}>
        <button className="primary" onClick={() => go("data")}>Upload the right row</button>
        {runs.length > 0 && <button onClick={() => go("footprint")}>Calculate again</button>}
        <button onClick={onDismiss}>Dismiss</button>
      </div>
    </div>
  );
}
