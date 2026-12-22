import { ReactNode } from "react";
import { Access } from "../api";

// A refusal as the API sends it: `detail`, the human sentence (ApiError.message), and
// `error.context`, the structure behind it. The sentence is shown as sent; each context
// field the caller does not render itself is listed under it, so nothing the server said
// is dropped. `message` repeats `detail`, so it is never listed twice.
export default function RefusalNotice({ error, lead, omit = [], children }:
    { error: any; lead?: string; omit?: string[]; children?: ReactNode }) {
  const ctx: Record<string, any> = error?.context || {};
  const rest = Object.entries(ctx).filter(([k]) => k !== "message" && !omit.includes(k));
  return (
    <div className="callout bad" style={{ marginTop: 12 }}>
      {lead && <b>{lead} </b>}
      {String(error?.message || error)}
      {rest.length > 0 && (
        <ul style={{ margin: "8px 0 0", paddingLeft: 18 }}>
          {rest.map(([k, v]) => (
            <li key={k}><code>{k}</code>: {show(v)}</li>
          ))}
        </ul>
      )}
      {children}
    </div>
  );
}

// In place of controls a read-only credential may not use: that it is read-only, what it
// cannot do here, and the credential the API resolved (from GET /me).
export function ReadOnlyNote({ access, cannot }: { access: Access; cannot: string }) {
  return (
    <div className="callout warn" style={{ marginBottom: 16 }}>
      <b>This credential is read-only.</b> {cannot}
      {access.why && <div className="muted" style={{ marginTop: 4 }}>{access.why}</div>}
    </div>
  );
}

const show = (v: any) =>
  v === "" ? "(empty)" : typeof v === "string" ? v : JSON.stringify(v);
