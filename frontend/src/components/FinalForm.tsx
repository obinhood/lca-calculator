import { ReactNode, useEffect, useRef, useState } from "react";
import RefusalNotice from "./RefusalNotice";
import { useOpener } from "./Said";

// An action the API never undoes and keeps a reason for: voiding a record, withdrawing a
// meter. The form says what it does (`children`, which say it is final), asks why, and asks
// once more before anything is sent. The page sends the request: it allows one at a time.
export default function FinalForm({ title, children, placeholder, kept, start, question, yes,
                                    doing, busy, sending, error, omit, notDone, unknown, reload,
                                    onSend, onCancel, onReload }:
    { title: string; children: ReactNode; placeholder: string; kept: string; start: string;
      question: string; yes: string; doing: string; busy: boolean; sending: boolean; error: any;
      omit?: string[]; notDone: string; unknown: string; reload: string;
      onSend: (reason: string) => void; onCancel: () => void; onReload: () => void }) {
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const backToOpener = useOpener();
  const why = useRef<HTMLTextAreaElement>(null);
  // A refusal answers the question: sending again starts from the reason.
  useEffect(() => { if (error) setConfirming(false); }, [error]);

  return (
    <div style={{ padding: "4px 0 10px" }}>
      <h3>{title}</h3>
      <p className="lead" style={{ margin: "6px 0 0" }}>{children}</p>
      <label className="field" style={{ marginTop: 12, maxWidth: 620 }}>Reason (required)
        <textarea ref={why} value={reason} rows={2} autoFocus disabled={busy} placeholder={placeholder}
                  onChange={(e) => { setReason(e.target.value); setConfirming(false); }} />
        <span className="hint">Kept with who {kept} it and when, for your organisation to
          read.</span>
      </label>

      {!confirming ? (
        <div className="row" style={{ marginTop: 12 }}>
          <button disabled={busy || !reason.trim()} onClick={() => setConfirming(true)}>
            {start}
          </button>
          <button disabled={busy} onClick={() => { onCancel(); backToOpener(); }}>Cancel</button>
          {!reason.trim() && <span className="muted">Give a reason first.</span>}
        </div>
      ) : (
        <div className="callout warn" style={{ marginTop: 12 }}>
          <b>{question}</b> This cannot be undone.
          <div className="row" style={{ marginTop: 10 }}>
            <button className="primary" onClick={() => onSend(reason.trim())} disabled={busy}
                    style={{ background: "var(--bad)", borderColor: "var(--bad)" }}>
              {sending ? doing : yes}
            </button>
            <button disabled={busy} autoFocus
                    onClick={() => { setConfirming(false); why.current?.focus(); }}>
              Keep it
            </button>
          </div>
        </div>
      )}

      {error && (
        <RefusalNotice error={error} answers omit={omit}
                       lead={error.status && error.status < 500 ? notDone
                         : `No answer from the server, so it is not known whether ${unknown}`}>
          <div style={{ marginTop: 8 }}>
            <button disabled={busy}
                    onClick={() => { backToOpener(); onReload(); }}>{reload}</button>
          </div>
        </RefusalNotice>
      )}
    </div>
  );
}
