import { Access, Settings } from "../api";
import SectorCard from "./SectorCard";

/** What this credential may do, in words, from GET /me's own answer. With no answer
 *  (`null`: not asked yet, or /me failed) it says nothing about capability at all: a
 *  sentence has no write gate behind it to catch a wrong claim. */
export const credentialPowers = (a: Access | null) =>
  a === null ? "This credential is your login. Keep it secret."
  : a.mayAdminister
    ? "This credential is your login and has full access to your organisation's data, "
      + "users, tokens and keys. Keep it secret; anyone with it can administer your "
      + "organisation."
  : a.mayWrite
    ? "This credential is your login. It can read and change your organisation's "
      + "inventory data and reports, but not manage users, tokens, keys or partners. Keep "
      + "it secret; anyone with it can change your inventory."
  : "This credential is your login. It can read your organisation's inventory and every "
    + "report, but not change them. Keep it secret; anyone with it can read your inventory.";

/** Which credential the API resolved: its kind, the person it belongs to and their role
 *  (if any), and its scope. */
const credentialKind = (a: Access) =>
  (a.kind === "org_key" ? "Organisation key"
    : `API token${a.tokenId !== null ? ` #${a.tokenId}` : ""}`)
  + (a.actor.startsWith("user:") ? ` of ${a.actor.slice("user:".length)}` : "")
  + (a.role ? `, role '${a.role}'` : "")
  + `, scope '${a.scopes}'`;

export default function SettingsPage({ settings, onChange, onSaved, access, meError,
                                       onRecheck }:
    { settings: Settings; onChange: (s: Settings) => void; onSaved?: () => void;
      access: Access | null; meError: string | null; onRecheck: () => void }) {
  return (
    <>
      <SectorCard settings={settings} onSaved={onSaved} access={access} />

      <div className="card">
        <h2>Your workspace</h2>
        <div className="scrolls" style={{ marginTop: 10 }}><table>
          <tbody>
            <tr>
              <td style={{ width: 200 }}><b>API key</b></td>
              <td><code>••••••••{settings.apiKey.slice(-6)}</code>
                <div className="muted" style={{ marginTop: 4 }}>{credentialPowers(access)}</div>
              </td>
            </tr>
            {access && (
              <tr>
                <td><b>Credential</b></td>
                <td>{credentialKind(access)}</td>
              </tr>
            )}
            <tr>
              <td><b>Status</b></td>
              {/* 'Connected' only once GET /me has answered for this credential. */}
              <td>{access ? <span className="badge ok">Connected</span>
                : meError ? <><span className="badge warn">Not confirmed</span>{" "}
                    <span className="muted">Could not confirm this credential with the
                      server: {meError}</span>{" "}
                    <button className="link" onClick={onRecheck}>Check again</button></>
                : <span className="muted">Checking this credential with the server…</span>}
              </td>
            </tr>
          </tbody>
        </table></div>
        <div className="row" style={{ marginTop: 14 }}>
          <button onClick={() => onChange({ ...settings, apiKey: "" })}>Sign out</button>
        </div>
      </div>

      <div className="card">
        <h2>Connection</h2>
        <p className="lead" style={{ marginTop: 6 }}>
          The API endpoint this app talks to. It defaults to the site you're on — only change it
          if you're pointing at a different server.
        </p>
        <label className="field" style={{ maxWidth: 420 }}>API base URL
          <input value={settings.baseUrl}
                 onChange={(e) => onChange({ ...settings, baseUrl: e.target.value })} />
        </label>
        <p className="muted" style={{ marginTop: 12 }}>
          Full API documentation is at <code>{settings.baseUrl}/docs</code>.
        </p>
      </div>
    </>
  );
}
