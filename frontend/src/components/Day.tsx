/** A date as the API gives it, in one piece: a browser may break a line at its hyphens, and
 *  "2025-04-" over "15" does not read as a day. */
export default function Day({ iso }: { iso: string }) {
  return <span className="day">{iso}</span>;
}
