// What a report, or the summary of a run, says to check beside its figures. It is no part of
// the verdict: a ready report that warns is ready. The pages showed `blockers` alone, so carbon
// neutrality read "Disclosure-ready" over a warning, "NOT neutral: 60 tCO2e residual remains",
// that its JSON and its PDF both carry.

// The keys that hold a warning or a blocker: those whose last word says so, as the PDF reads
// them (`_kind` in app/services/filed_document.py), and by name one whose last word does not.
const WARNS = /(^|_)warnings?$|^removals_not_carried$/i;
const BLOCKS = /(^|_)blockers?$/i;

/** Every text under a key that `names`, at any depth, the shallowest first, each once. */
function textsUnder(names: RegExp, payload: any): string[] {
  const found = new Set<string>();
  for (let level = [payload ?? {}]; level.length;) {
    const deeper: any[] = [];
    for (const [key, held] of level.flatMap((o) => Object.entries<any>(o))) {
      if (names.test(key))
        for (const text of Array.isArray(held) ? held : [held])
          if (typeof text === "string" && text.trim()) found.add(text);
      if (held && typeof held === "object") deeper.push(held);
    }
    level = deeper;
  }
  return [...found];
}

export const warningsIn = (payload: any) => textsUnder(WARNS, payload);

/** What stands in the way of a report: its own list, or where it has none (CSDDD, TCFD) those
 *  of the parts it is made of. */
export const blockersOf = (report: any): string[] =>
  Array.isArray(report?.blockers) ? report.blockers : textsUnder(BLOCKS, report);

/** `shown`: the texts of `of` that the page shows in another place. `blockers`: those a report
 *  gives beside a verdict that it is ready, which they do not touch. */
export default function Warnings({ of, shown, ready, blockers = [] }:
    { of: any; shown: any[]; ready?: boolean; blockers?: string[] }) {
  const texts = [...new Set([...blockers, ...warningsIn(of)])]
    .filter((text) => !shown.includes(text));
  if (!texts.length) return null;
  return (
    <div className="callout warn" style={{ margin: "14px 0" }}>
      <b>{ready ? "Ready, with something to check" : "Something to check"}</b>
      <ul style={{ margin: "8px 0 0", paddingLeft: 18 }}>
        {texts.map((text) => <li key={text} style={{ marginBottom: 4 }}>{text}</li>)}
      </ul>
    </div>
  );
}
