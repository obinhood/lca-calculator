// What a report, or the summary of a run, says to check beside its figures. It is no part of
// the verdict: a ready report that warns is ready. The pages showed `blockers` alone, so carbon
// neutrality read "Disclosure-ready" over a warning, "NOT neutral: 60 tCO2e residual remains",
// that its JSON and its PDF both carry.

// The keys that hold a warning: those whose last word says so, as the PDF reads them (`_kind`
// in app/services/filed_document.py), and by name the one whose last word does not.
const WARNS = /(^|_)warnings?$|^removals_not_carried$/i;

/** Every text under such a key, at any depth, the shallowest first, each once. */
export function warningsIn(payload: any): string[] {
  const found = new Set<string>();
  for (let level = [payload ?? {}]; level.length;) {
    const deeper: any[] = [];
    for (const [key, held] of level.flatMap((o) => Object.entries<any>(o))) {
      if (WARNS.test(key))
        for (const text of Array.isArray(held) ? held : [held])
          if (typeof text === "string" && text.trim()) found.add(text);
      if (held && typeof held === "object") deeper.push(held);
    }
    level = deeper;
  }
  return [...found];
}

/** `shown`: the texts of `of` that the page shows in another place. */
export default function Warnings({ of, shown, ready }:
    { of: any; shown: any[]; ready?: boolean }) {
  const texts = warningsIn(of).filter((text) => !shown.includes(text));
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
