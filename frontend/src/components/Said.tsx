import { CSSProperties, ReactNode, useEffect, useRef, useState } from "react";

/** How much of the top of the window the header that stays there takes. */
const headerHeight = () => document.querySelector<HTMLElement>(".topbar")?.offsetHeight ?? 0;

/** Moves the keyboard, and a screen reader with it, to `el`, and the window to it where it is
 *  out of sight, clear of the header that stays at the top. What is in the bar that moves
 *  ticked rows is in sight already: the window is left alone, and no row in it moves. */
export function pointAt(el: HTMLElement | null) {
  if (!el) return;
  el.focus({ preventScroll: true });
  if (el.closest(".move-bar")) return;
  el.style.scrollMarginTop = `${headerHeight() + 12}px`;
  el.scrollIntoView({ block: "nearest" });
}

/** For the bar that comes up at the bottom of the window once a row is ticked: scrolls by as
 *  much of that row as it hides, by nothing where it hides none of it, and never so far that
 *  the row goes under the header instead. `box` is the tick box pressed. */
export function clearOfBar(box: HTMLElement | null) {
  const row = box?.closest("tr"), bar = row?.closest(".rows")?.querySelector(".move-bar");
  if (!row || !bar) return;
  const { top, bottom } = row.getBoundingClientRect();
  const by = Math.min(bottom - bar.getBoundingClientRect().top, top - headerHeight());
  if (by > 0) window.scrollBy(0, by);
}

/** For the message that says what an action did. The button that sent it is gone or disabled
 *  by then, which leaves the focus on the page itself, so it goes to the message, once for
 *  each `of`: the answer or the error it is about, null for none. Taking the focus is what
 *  has it read out, so it is no live region (role="status") too: that reads it out twice. */
export function useSaid(of: unknown) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { if (of) pointAt(ref.current); }, [of]);
  return ref;
}

export default function Said({ of, className, style, children }:
    { of: unknown; className: string; style?: CSSProperties; children: ReactNode }) {
  return <div ref={useSaid(of)} tabIndex={-1} className={className} style={style}>{children}</div>;
}

/** What had the focus when a form was opened, which takes it back when the form goes unsent. */
export function useOpener() {
  const [opener] = useState(() => (typeof document === "undefined" ? null
    : document.activeElement as HTMLElement | null));
  return () => opener?.focus();
}
