import { ItemsPage } from "../api";

// Which rows of a list are on screen, and the way to the rest. The numbers are those of the
// page SHOWN, not of the one asked for: until a new page answers, the old one stays up.
export default function Pager({ view, what, size, asked, disabled, onOffset }:
    { view: ItemsPage; what: string; size: number; asked: number; disabled?: boolean;
      onOffset: (offset: number) => void }) {
  const n = view.items.length;
  return (
    <div className="row" style={{ marginBottom: 6 }}>
      <span className="muted">
        {n > 0 ? `${what} ${(view.offset + 1).toLocaleString()}–` +
                 `${(view.offset + n).toLocaleString()} of ` +
                 `${view.total_matched.toLocaleString()}, newest first`
          : `Nothing is left on this page. There are ${view.total_matched.toLocaleString()} ` +
            `in all.`}
        {asked !== view.offset && " · loading the next page…"}
      </span>
      <span style={{ flex: 1 }} />
      <button disabled={disabled || view.offset === 0}
              onClick={() => onOffset(Math.max(0, view.offset - size))}>Previous</button>
      <button disabled={disabled || !view.has_more}
              onClick={() => view.next_offset != null && onOffset(view.next_offset)}>
        Next
      </button>
    </div>
  );
}
