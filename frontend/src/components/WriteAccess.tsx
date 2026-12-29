import { useState } from "react";
import { Access, readOnly } from "../api";
import { ReadOnlyNote } from "./RefusalNotice";

/** Whether a page offers its write controls: only once GET /me said this credential may
 *  write. `null` (not answered yet, or /me failed) is not a yes, and is no claim either
 *  way. A write refused 403 all the same (`setRefused`) turns the page read-only, with the
 *  server's reason. */
export function useWriteAccess(access: Access | null) {
  const [refused, setRefused] = useState<string | null>(null);
  const shown: Access | null = refused && access ? { ...access, mayWrite: false, why: refused }
    : access;
  return { shown, canWrite: shown?.mayWrite === true, refused, setRefused };
}

/** In place of write controls: that the credential is read-only, or that the server has not
 *  said yet what it may do, and how to ask again. Nothing for one that may write. `refused`:
 *  the reason a write was just refused with, which this note then answers. */
export default function WriteAccessNote({ shown, cannot, actions, meError, refused, onRecheck }:
    { shown: Access | null; cannot: string; actions: string; meError: string | null;
      refused: string | null; onRecheck: () => void }) {
  const ro = readOnly(shown);
  if (ro) return <ReadOnlyNote access={ro} cannot={cannot} refused={refused} />;
  if (shown) return null;
  return (
    <p className="muted">{actions} once the server has said this credential may
      write.{meError && <> Asking it failed: {meError}.{" "}
        <button className="link" onClick={onRecheck}>Check again</button></>}</p>
  );
}
