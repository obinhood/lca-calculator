import { Activity, VoidActivityResult } from "../api";
import type { Page } from "../App";
import { activityLine } from "../activityText";
import FinalForm from "./FinalForm";
import Said from "./Said";

// Void one activity (POST /activities/{id}/void). The API requires a reason and records who
// voided it and when. The page sends the request.
export default function ActivityVoid({ activity, busy, sending, error, onVoid, onCancel,
                                       onReload }:
    { activity: Activity; busy: boolean; sending: boolean; error: any;
      onVoid: (reason: string) => void; onCancel: () => void; onReload: () => void }) {
  const what = activityLine(activity);
  return (
    <FinalForm title={`Void activity #${activity.id}`} kept="voided" start="Void this row…"
               placeholder="e.g. typed 100,000 kWh for 10,000"
               question={`Void activity #${activity.id}${what && ` (${what})`}?`}
               yes={`Yes, void #${activity.id}`} doing="Voiding…"
               busy={busy} sending={sending} error={error} omit={["voided_at"]}
               notDone="Not voided."
               unknown={"this row was voided. Reload the list to see. Voiding it again is " +
                 "safe: a voided row is refused, not changed."}
               reload="Reload the list" onSend={onVoid} onCancel={onCancel} onReload={onReload}>
      A voided row stays in this list, and no new calculation counts it. <b>This is final: a
      void cannot be undone.</b> To correct the row, void it, then upload the right one.
    </FinalForm>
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
    <Said of={r} className="callout info" style={{ marginBottom: 16 }}>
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
    </Said>
  );
}
