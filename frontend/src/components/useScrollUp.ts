import { useEffect, useRef } from "react";

/** Scrolls to the top of the page, where the outcome of an action is shown. An answer can
 *  come after the user has opened another page, which it must not move. */
export function useScrollUp() {
  const here = useRef(false);
  useEffect(() => { here.current = true; return () => { here.current = false; }; }, []);
  return () => { if (here.current) window.scrollTo(0, 0); };
}
