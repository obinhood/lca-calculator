import { useState } from "react";
import { AddCrosswalkRowsResult, api, CodePair, CrosswalkRowInput, Settings } from "../api";
import { SESSION_GONE } from "./Home";
import RefusalNotice from "./RefusalNotice";

// THE ENTRY FORMAT, one row per line:  from_code,to_code[,partial][,note]
// The note is everything after the third comma, so it may contain commas. Blank lines are
// skipped. Only what is unambiguous is refused here (no from_code, no to_code, a header
// line); everything else, including a `partial` word this parser does not recognise, is
// sent as typed so the server's all-or-nothing refusal names it with the other bad rows.
const PARTIAL_TRUE = new Set(["partial", "true", "yes", "y", "1"]);
const PARTIAL_FALSE = new Set(["", "false", "no", "n", "0"]);

export type LineProblem = { line: number; text: string; problems: string[] };
export type Parsed = {
  rows: CrosswalkRowInput[];
  lines: number[];             // lines[i]: the 1-based line rows[i] came from
  texts: string[];             // texts[i]: that line as typed
  problems: LineProblem[];
};

export function parseRows(input: string): Parsed {
  const out: Parsed = { rows: [], lines: [], texts: [], problems: [] };
  input.split(/\r?\n/).forEach((text, i) => {
    if (!text.trim()) return;
    const parts = text.split(",");
    const from = parts[0].trim();
    const to = (parts[1] ?? "").trim();
    const flag = (parts[2] ?? "").trim();
    const note = parts.slice(3).join(",").trim();
    const problems: string[] = [];
    if (from.toLowerCase() === "from_code" && to.toLowerCase() === "to_code") {
      problems.push("this is a header line, not a mapping; remove it");
    } else {
      if (!from) problems.push("no from_code before the first comma");
      if (!to) problems.push("no to_code: each line needs from_code,to_code");
      // Rows can never be removed, so a quote pasted from a quoted CSV export would be
      // stored in the code for good. Notes may contain quotes; codes may not.
      if ([from, to, flag].some((f) => f.includes('"'))) {
        problems.push("a code is in quotes; this format is not quoted CSV, so remove them");
      }
    }
    if (problems.length) {
      out.problems.push({ line: i + 1, text, problems });
      return;
    }
    const row: CrosswalkRowInput = { from_code: from, to_code: to };
    if (PARTIAL_TRUE.has(flag.toLowerCase())) row.partial = true;
    else if (!PARTIAL_FALSE.has(flag.toLowerCase())) row.partial = flag;
    if (note) row.note = note;
    out.rows.push(row); out.lines.push(i + 1); out.texts.push(text);
  });
  return out;
}

type Outcome =
  | { kind: "added"; result: AddCrosswalkRowsResult }
  | { kind: "local"; problems: LineProblem[] }
  | { kind: "refused"; error: any; sent: Parsed }
  | { kind: "no-answer"; error: any };

export default function CrosswalkAddRows({ settings, crosswalkId, toScheme, onAdded,
                                           onReadOnly, onAuthError }:
    { settings: Settings; crosswalkId: number; toScheme: string; onAdded: () => void;
      onReadOnly: (why: string) => void; onAuthError: (why: string) => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const lineCount = text.split(/\r?\n/).filter((l) => l.trim()).length;

  const submit = async () => {
    const parsed = parseRows(text);
    if (parsed.problems.length) { setOutcome({ kind: "local", problems: parsed.problems }); return; }
    setBusy(true); setOutcome(null);
    try {
      const result = await api.addOwnCrosswalkRows(settings, crosswalkId, parsed.rows);
      setOutcome({ kind: "added", result });
      setText("");
      onAdded();
    } catch (e: any) {
      if (e?.status === 401) onAuthError(SESSION_GONE);
      else if (e?.status === 403) onReadOnly(e.message);
      else if (e?.status && e.status < 500) setOutcome({ kind: "refused", error: e, sent: parsed });
      else setOutcome({ kind: "no-answer", error: e });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card">
      <h2>Add rows</h2>
      <p className="lead" style={{ marginTop: 6 }}>
        One row per line: <code>from_code,to_code[,partial][,note]</code>
      </p>
      <ul className="muted" style={{ margin: "6px 0 0", paddingLeft: 18 }}>
        <li><b>from_code</b> is your ledger code; <b>to_code</b> is its {toScheme} code.</li>
        <li><b>partial</b> (optional): <code>partial</code>, <code>yes</code>,
          {" "}<code>true</code> or <code>1</code> marks a correspondence that holds only in
          part. Leave it empty, or write <code>no</code>, for a full one.</li>
        <li><b>note</b> (optional) is everything after the third comma, so it may contain
          commas.</li>
        <li>Fields are separated by commas and not quoted. Codes are stored trimmed and in
          upper case. Blank lines are skipped. At most 5,000 rows a batch.</li>
        <li>A batch is all or nothing: if any row is refused, none is added and every
          refused row is listed. A row already in the table is reported and left exactly as
          stored; to change one, register a new table version.</li>
      </ul>

      <textarea value={text} onChange={(e) => setText(e.target.value)} rows={8}
                spellCheck={false} aria-label="Rows to add, one per line"
                placeholder={"6100,44121600\n6200,72101500,partial,Facilities: repairs only"}
                style={{ width: "100%", marginTop: 12, fontFamily: "ui-monospace, monospace" }} />

      <div className="row" style={{ marginTop: 10 }}>
        <button className="primary" onClick={submit} disabled={!lineCount || busy}>
          {busy ? "Adding…" : `Add ${lineCount || ""} row${lineCount === 1 ? "" : "s"}`}
        </button>
      </div>

      {outcome && <OutcomeView outcome={outcome} />}
    </div>
  );
}

function OutcomeView({ outcome }: { outcome: Outcome }) {
  if (outcome.kind === "added") {
    const r = outcome.result;
    return (
      <div className="callout info" style={{ marginTop: 12 }}>
        <b>Added {r.added} row{r.added === 1 ? "" : "s"} to version {r.table_version}.</b>
        {r.already_present.length > 0 && (
          <div style={{ marginTop: 6 }}>
            {r.already_present.length} already in the table, left exactly as stored:{" "}
            <Pairs pairs={r.already_present} />
          </div>
        )}
        {r.repeated_in_batch.length > 0 && (
          <div style={{ marginTop: 6 }}>
            {r.repeated_in_batch.length} repeated an earlier line of this batch; only the
            first was added: <Pairs pairs={r.repeated_in_batch} />
          </div>
        )}
        {/* The server's note speaks of rows already present; it is also sent when the
            only repeats were within the batch, which the line above already explains. */}
        {r.note && r.already_present.length > 0 && <div style={{ marginTop: 6 }}>{r.note}</div>}
      </div>
    );
  }
  if (outcome.kind === "local") {
    return (
      <div className="callout bad" style={{ marginTop: 12 }}>
        <b>Nothing was sent.</b> Fix these lines first:
        <LineTable items={outcome.problems} />
      </div>
    );
  }
  if (outcome.kind === "no-answer") {
    return (
      <RefusalNotice error={outcome.error}
                     lead={"No answer from the server, so it is not known whether these rows " +
                           "were added. Reload the table to check; sending the batch again " +
                           "is safe, as rows already present are reported, not duplicated."} />
    );
  }
  const { error, sent } = outcome;
  const bad: { index: number; problems: string[] }[] = error.context?.bad_rows || [];
  const count: number = error.context?.bad_row_count ?? bad.length;
  return (
    <RefusalNotice error={error} omit={["bad_rows", "bad_row_count"]}
                   lead={bad.length ? "Nothing was added: a batch is all or nothing."
                                    : "Nothing was added."}>
      {bad.length > 0 && (
        <>
          <LineTable items={bad.map((b) => ({
            line: sent.lines[b.index] ?? b.index + 1,
            text: sent.texts[b.index] ?? "", problems: b.problems }))} />
          <div style={{ marginTop: 6 }}>
            The server numbers rows from 0 and does not count blank lines; the Line column
            is the line in the box above.
          </div>
        </>
      )}
      {count > bad.length && (
        <div style={{ marginTop: 6 }}>
          …and {count - bad.length} more refused row{count - bad.length === 1 ? "" : "s"} the
          server did not list. Fix these and send the batch again to see them.
        </div>
      )}
    </RefusalNotice>
  );
}

function LineTable({ items }: { items: LineProblem[] }) {
  return (
    <table style={{ marginTop: 8, background: "var(--surface)" }}>
      <thead><tr><th>Line</th><th>As typed</th><th>Why</th></tr></thead>
      <tbody>
        {items.map((p) => (
          <tr key={p.line}>
            <td>{p.line}</td>
            <td><code style={{ wordBreak: "break-all" }}>{p.text}</code></td>
            <td>{p.problems.join("; ")}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

const SHOWN = 20;

function Pairs({ pairs }: { pairs: CodePair[] }) {
  return (
    <>
      {pairs.slice(0, SHOWN).map((p, i) => (
        <span key={i}>{i > 0 && ", "}<code>{p.from_code} → {p.to_code}</code></span>
      ))}
      {pairs.length > SHOWN && <> and {pairs.length - SHOWN} more</>}
    </>
  );
}
