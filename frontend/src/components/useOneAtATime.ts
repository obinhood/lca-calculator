import { useRef, useState } from "react";

/** One write at a time for a page: two out together could answer in either order, and the
 *  page would show the older one's outcome. `sending` names the one that is out, null for
 *  none. A 403 is `onReadOnly`'s, with the server's reason; any other failure `onFailed`'s.
 *  A 401 is App's (api.ts hands it over before this runs): it signs out. */
export function useOneAtATime(onReadOnly: (why: string) => void) {
  const acting = useRef(false);
  const [sending, setSending] = useState<string | null>(null);
  const alone = async (what: string, send: () => Promise<void>, onFailed: (e: any) => void) => {
    if (acting.current) return;
    acting.current = true; setSending(what);
    try {
      await send();
    } catch (e: any) {
      if (e?.status === 403) onReadOnly(e.message);
      else onFailed(e);
    } finally {
      acting.current = false; setSending(null);
    }
  };
  return { sending, alone };
}

export type Alone = ReturnType<typeof useOneAtATime>["alone"];
