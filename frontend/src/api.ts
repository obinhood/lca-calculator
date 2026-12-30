// Thin API client. The key is held in memory + localStorage; every org-scoped
// call carries X-API-Key. All errors surface the server's detail message.

export type Settings = { baseUrl: string; apiKey: string };

export function loadSettings(): Settings {
  // In the deployed single-service demo the API serves this very page, so default to the
  // SAME origin and everything works with no configuration. Under the Vite dev server
  // (:5173) the API runs separately, so fall back to the local API port there.
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const devDefault = origin.includes(":5173") ? "http://127.0.0.1:8000" : origin;
  return {
    baseUrl: localStorage.getItem("baseUrl") || devDefault,
    apiKey: localStorage.getItem("apiKey") || "",
  };
}

export function saveSettings(s: Settings) {
  localStorage.setItem("baseUrl", s.baseUrl);
  localStorage.setItem("apiKey", s.apiKey);
}

/** The window every paginated collection carries. `next_offset` is null on the last
 *  page, so a client looping on it terminates. */
export type Page = {
  limit: number; offset: number; returned: number;
  total_matched: number; has_more: boolean; next_offset: number | null;
};
export type ReviewPage = { activities: any[]; page: Page };
export type RunsPage = { runs: any[]; page: Page };
export type FactorsPage = { factors: any[]; page: Page };
/** `exclusions`: null, with a note why, where what the run stored cannot be read. */
export type LineagePage = { run: any; exclusions: any[] | null; exclusions_note?: string;
                            page: Page; line_items: any[] };

/** The generic list endpoints (`/reporting_periods`, `/entities`, …) carry their own
 *  envelope: `items` plus limit/offset/has_more, not the `page` block above. */
export type ItemsPage<T = any> = {
  items: T[]; total_matched: number;
  limit: number; offset: number; has_more: boolean; next_offset: number | null;
};

export type ReportingPeriod = {
  id: number; label: string;
  start_date: string | null; end_date: string | null; frozen: boolean;
  frozen_at?: string | null;     // null on one frozen before the time was recorded
};

/** The reporting period a run covers, in words, from the periods the caller has READ.
 *  Only a run whose `reporting_period_id` is null is whole-history. A run with a period id
 *  is scoped to that period whether or not its label has been read (the periods may be
 *  unanswered, their read may have failed, or the period may be past the page read), so
 *  it is named by its id, never called whole-history. `withDates` adds the period's span. */
export const runPeriodLabel = (run: { reporting_period_id?: number | null },
                               periods: ReportingPeriod[], withDates = false): string => {
  if (run.reporting_period_id === null) return "whole history";
  if (run.reporting_period_id === undefined) return "reporting period not stated";
  const p = periods.find((x) => x.id === run.reporting_period_id);
  if (!p) return `reporting period #${run.reporting_period_id}`;
  return withDates ? `${p.label} (${p.start_date} → ${p.end_date})` : p.label;
};

/** GET /me: the principal behind the stored credential and what it may do. `may_write`
 *  and `may_administer` are the properties the API's own gates read. */
export type Me = {
  organisation: { id: number; name: string };
  credential: { kind: string; token_id: number | null };   // "org_key" or "token"
  user: { id: number; email: string; role: string } | null;
  scopes: string; may_write: boolean; may_administer: boolean; actor: string;
};

/** What a page needs from GET /me: whether to offer write controls and, when not, which
 *  credential the API resolved. Decided HERE and nowhere else, so every page tells a
 *  read-only user the same thing. A page given `null` (not asked yet, or /me could not be
 *  read) shows its controls and lets the API's write gate decide: a refused write is a
 *  403 that says why and leaves the user signed in. What `null` must never do is put a
 *  claim about the credential into words: nothing has said what it may do.
 *  `mayAdminister`, `kind`, `role` and `scopes` are /me's own, for Settings to say what
 *  this credential is. */
export type Access = {
  mayWrite: boolean; mayAdminister: boolean;
  kind: string; tokenId: number | null; role: string | null; scopes: string; actor: string;
  why?: string;
};
export const accessFrom = (me: Me): Access => ({
  mayWrite: me.may_write, mayAdminister: me.may_administer,
  kind: me.credential.kind, tokenId: me.credential.token_id ?? null,
  role: me.user ? me.user.role : null, scopes: me.scopes, actor: me.actor,
  ...(me.may_write ? {} : {
    why: `Signed in as ${me.actor} (scope '${me.scopes}'` +
         (me.user ? `, role '${me.user.role}'` : "") + ").",
  }),
});
/** The access to act on when it is read-only, else null: `if (ro)` reads as intended. */
export const readOnly = (a: Access | null): Access | null => (a && !a.mayWrite ? a : null);

/** One version of this organisation's OWN chart-of-accounts crosswalk. Add-only: there is
 *  no edit or delete, so a changed mapping is a new `table_version`. `actor` names who
 *  registered it, as the API records it (`user:<email>`, `token:<id>` or `org_key`).
 *  A RETIRED version (`retired_at` set) answers no new lookup and takes no more rows, but
 *  is kept, because frozen runs name it; it is never reinstated. */
export type OwnCrosswalk = {
  id: number; organisation_id: number; from_scheme: string; to_scheme: string;
  source: string; table_version: string; licence: string | null; url: string | null;
  uncitable: boolean; created_at: string | null;
  actor: string | null; actor_user_id: number | null;
  retired_at: string | null; retired_actor: string | null;
  retired_actor_user_id: number | null; retirement_reason: string | null;
};
export type CrosswalkRow = {
  id: number; crosswalk_id: number; from_code: string; to_code: string;
  partial: boolean; note: string | null;
  actor: string | null; actor_user_id: number | null; created_at: string | null;
};
/** GET /crosswalks/own/{id}: the table and one page of its rows, oldest first. */
export type OwnCrosswalkView = {
  crosswalk: OwnCrosswalk & { owner: string };
  mappings: CrosswalkRow[];
  total_matched: number; limit: number; offset: number;
  has_more: boolean; next_offset: number | null;
};
/** `registered: false` with `idempotent: true` means the organisation already had this
 *  version; the body is then that table, unchanged. */
export type RegisterCrosswalkResult = OwnCrosswalk & {
  owner: string; registered: boolean; idempotent?: boolean; reason?: string;
};
/** A row as POSTed. `partial` is left a string when the preparer typed a word the client
 *  does not recognise, so the server's refusal names that row with the rest. */
export type CrosswalkRowInput = {
  from_code: string; to_code: string; partial?: boolean | string; note?: string;
};
export type CodePair = { from_code: string; to_code: string };
export type AddCrosswalkRowsResult = {
  crosswalk_id: number; table_version: string; added: number;
  already_present: CodePair[]; repeated_in_batch: CodePair[]; note: string | null;
};
/** POST /crosswalks/own/{id}/retire. `retired: false` with `idempotent: true` means it
 *  was already retired; `crosswalk` then carries the first retirement's when, who and why.
 *  Exactly one of the two `unpinned_hops_now_*` fields is non-null. */
export type RetireCrosswalkResult = {
  retired: boolean; idempotent?: boolean; crosswalk: OwnCrosswalk & { owner: string };
  unpinned_hops_now_resolve_against: { id: number; table_version: string } | null;
  unpinned_hops_now_unresolved_because: string | null;
  frozen_runs: string;
};

/** What POST /mappings/{id}/approve and /override answer. `warnings` says why a run will
 *  refuse the line as it is now bound: [] when there is nothing to say. */
export type MappingDecision = {
  activity_id: number; factor_id: number; mapping_status: string; warnings: string[];
};

/** One row of GET /activities. A VOIDED row (`voided_at` set) stays listed, and no run
 *  counts it. `entity_id` null: it belongs to the organisation itself. `coverage_start` and
 *  `coverage_end`: the days it declares it covers. `null_reasons` says why a stored value is
 *  served as null. */
export type Activity = {
  id: number; date: string | null; category: string | null; subcategory: string | null;
  description: string | null; quantity: number | null; unit: string | null;
  geo: string | null; source_file: string | null; entity_id: number | null;
  mapping_status: string | null; coverage_start: string | null; coverage_end: string | null;
  voided_at: string | null; void_reason: string | null; voided_actor: string | null;
  null_reasons?: Record<string, string>;
};
/** The part of the activity list to read; what is left out narrows nothing. The API refuses
 *  a value it cannot read. `to_organisation`: the organisation's own, of no entity. */
export type ActivityFilter = {
  entity_id?: number; to_organisation?: boolean; category?: string; source_file?: string;
  date_from?: string; date_to?: string; mapping_status?: string;
};
/** POST /activities/{id}/void. `runs_that_froze_it` keep their figures and are out of date
 *  until computed again; a run that only counted the row as unmatched is not among them. */
export type VoidActivityResult = {
  voided: boolean;
  activity: Omit<Activity, "entity_id" | "mapping_status" | "coverage_start" | "coverage_end">;
  runs_that_froze_it: number[]; findings_superseded: number[]; note: string;
};

/** What a reporting entity states. null is "not stated", which is never "no". */
export type EntityFacts = {
  name: string; entity_ref: string | null; accounting_category: string;
  equity_share_pct: number | null; equity_share_basis: string | null;
  financial_control: boolean | null; joint_financial_control: boolean | null;
  operational_control: boolean | null; control_rationale: string | null;
  in_consolidated_accounting_group: boolean | null;
  effective_from: string | null; effective_to: string | null;
};
/** `declared_actor` stated the ownership and control last, at `declared_at` (null while
 *  they were never corrected: then `created_at`). A WITHDRAWN entity (`withdrawn_at` set)
 *  stays listed, and a live one may have its name since, so its id tells them apart. */
export type Entity = EntityFacts & {
  id: number; created_at: string | null;
  declared_actor: string | null; declared_at: string | null;
  withdrawn_at?: string | null; withdrawn_actor?: string | null;
  withdrawn_reason?: string | null;
};
/** Only the facts to change: a key present is set, present as null is cleared, absent is
 *  left alone. A share typed as no number is sent as typed, for the server to refuse. */
export type EntityFields = { [K in keyof EntityFacts]?: EntityFacts[K] | string | null };
export type EntityCorrection = {
  id: number; at: string; actor: string | null; reason: string;
  changes: Record<string, { before: unknown; after: unknown }>;
};
/** A live removal record in the way of a withdrawal. One that a live record reverses cannot
 *  be voided before that one, which may belong to another entity (`entity_id`). */
export type HeldRemoval = {
  id: number; entity_id: number | null; record_kind: string; reverses_record_id: number | null;
  removal_category: string; method: string; quantity_tco2e: number | null;
  as_of_date: string | null; null_reasons?: Record<string, string>;
};
export type HeldMeter = {
  id: number; metering_point: string; entity_id: number | null; label: string | null;
  active_from: string | null; active_to: string | null;
};
/** What refuses an entity's withdrawal now: how many of each, and the first records, the
 *  removals in the order they can be voided (another entity's too, if it must go first). */
export type StillAttributed = {
  activities: number; removals: number; meters: number;
  removal_records: HeldRemoval[]; meter_records: HeldMeter[];
};
/** GET /entities/{id}/history: corrections oldest first. */
export type EntityHistory = {
  entity: Entity; as_declared: Entity; corrections: EntityCorrection[];
  still_attributed: StillAttributed;
};
/** POST /entities/{id}/correct and /withdraw. */
export type EntityWriteResult = { entity: Entity; boundary_changed: boolean; note: string };

/** POST /activities/entity. It says how many it moved, and not which runs counted them. */
export type MoveResult = { updated: number; note: string };
// Where to, as that call takes it: the organisation itself is said, never an entity left out.
const towards = (to: number | null) => (to === null ? { to_organisation: true } : { entity_id: to });

/** A 401 says the credential a request carried is no longer accepted: unknown, rotated,
 *  revoked, expired, or its user suspended. ONE place decides what that means for the
 *  session. App registers it here; `request` and `exportReport` call it with the error
 *  and the settings the request was SENT with, before they throw, so no page needs (or
 *  has) a 401 branch of its own, reads included. The sent-with settings are the point:
 *  the 401 can answer a credential the user has already left, and only App knows which
 *  credential is live now. A request that carried no key has no session to lose (the
 *  sign-up's 401 means registration is closed), and a caller that judges a key itself,
 *  before admitting it (SignIn), opts out with `ownAuth`. */
export type SessionGone = (e: ApiError, sentWith: Settings) => void;
let sessionGone: SessionGone | null = null;
export const onSessionGone = (handler: SessionGone | null) => { sessionGone = handler; };
const failed = (s: Settings, e: ApiError, ownAuth = false): ApiError => {
  if (e.status === 401 && s.apiKey && !ownAuth) sessionGone?.(e, s);
  return e;
};

/** What the API answers, on purpose, for an unknown key, a rotated organisation key and a
 *  revoked one alike. It does not say the workspace is gone. */
export const KEY_NOT_ACCEPTED = "invalid or revoked API key";
/** What the API answers for a token whose ORGANISATION was revoked: every credential the
 *  organisation issued stops, its owners' included, and only an operator can lift it
 *  (rotating the key needs a live credential of the owner's). */
export const ORG_REVOKED = "the organisation this token belongs to is revoked";

async function request<T = any>(s: Settings, method: string, path: string,
                       opts: { params?: Record<string, string | number | boolean | undefined>,
                               body?: FormData, json?: unknown,
                               ownAuth?: boolean, keepEmpty?: boolean } = {}): Promise<T> {
  const url = new URL(s.baseUrl + path);
  // An empty input is an unfilled one, and is not sent; unless "" is itself the answer
  // the call gives (`keepEmpty`): the profile's "none" for listings and jurisdictions.
  for (const [k, v] of Object.entries(opts.params || {})) {
    if (v !== undefined && (v !== "" || opts.keepEmpty)) url.searchParams.set(k, String(v));
  }
  const headers: Record<string, string> = s.apiKey ? { "X-API-Key": s.apiKey } : {};
  if (opts.json !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(url.toString(), {
    method,
    headers,
    body: opts.json !== undefined ? JSON.stringify(opts.json) : opts.body,
  });
  const text = await res.text();
  let json: any = null;
  try { json = text ? JSON.parse(text) : null; } catch { /* plaintext */ }
  if (!res.ok) {
    // Carry the HTTP status so callers can tell "your key is dead" (401/403) apart from a
    // genuine data problem. A stale key in localStorage — e.g. after the demo database was
    // reset by a redeploy — otherwise looks like every action silently failing.
    const detail = json?.detail;
    const msg = typeof detail === "string" ? detail
      : detail ? JSON.stringify(detail) : `${res.status}: ${text.slice(0, 200)}`;
    const ctx = json?.error?.context;
    throw failed(s, new ApiError(msg, res.status,
                       ctx && typeof ctx === "object" && !Array.isArray(ctx) ? ctx : undefined),
                 opts.ownAuth);
  }
  return json as T;
}

export class ApiError extends Error {
  status: number;
  /** `error.context` from the error envelope: the structure behind `detail`, such as
   *  every bad row of a refused batch. Absent when the refusal has nothing more to say. */
  context?: Record<string, any>;
  constructor(message: string, status: number, context?: Record<string, any>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.context = context;
  }
}

// Only a 401 means the session is gone, and `onSessionGone` above is the one place that
// acts on it. A 403 is a credential that works but may not do this (read-only, or an
// auditor's), so a page shows the server's reason and keeps the user signed in.
export const isAuthError = (e: any) => e?.status === 401 || e?.status === 403;

export const api = {
  register: (s: Settings, name: string, sector?: string) =>
    request(s, "POST", "/organisations", { params: { name, sector } }),
  // Reference data the sign-up form needs BEFORE a key exists, so it is deliberately
  // callable with an empty one.
  publicSectors: (s: Settings) => request({ ...s, apiKey: "" }, "GET", "/sectors"),
  // Prove a key works before admitting it. Accepting a key optimistically and only
  // discovering it is dead on the next screen turns "wrong key" into "the app is broken":
  // /runs is org-scoped and cheap, so a 200 means the key resolves to a live tenant.
  // `ownAuth`: a key not yet admitted has no session to end; the caller words the 401.
  verifyKey: (s: Settings) => request(s, "GET", "/runs", { params: { limit: 1 }, ownAuth: true }),
  upload: (s: Settings, file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return request(s, "POST", "/activities/upload_csv", { body: fd });
  },
  // Paginated: returns { activities, page }. The `page` block is the point — the queue
  // used to truncate at 500 rows with nothing saying so, so clearing a page looked
  // exactly like clearing the queue.
  reviewQueue: (s: Settings, limit = 100, offset = 0): Promise<ReviewPage> =>
    request<ReviewPage>(s, "GET", "/mappings/review", { params: { limit, offset } }),
  approve: (s: Settings, activityId: number) =>
    request<MappingDecision>(s, "POST", `/mappings/${activityId}/approve`),
  override: (s: Settings, activityId: number, factorId: number) =>
    request<MappingDecision>(s, "POST", `/mappings/${activityId}/override`,
                             { params: { factor_id: factorId } }),
  // Returns { factors, page }. `q` searches category/subcategory/source/geography; the
  // dropdown used to receive the first 200 catalogue rows with no filter and no way to
  // reach the rest, so most of the catalogue could not be chosen at all.
  factors: (s: Settings,
            opts: { category?: string; q?: string; limit?: number } = {}): Promise<FactorsPage> =>
    request<FactorsPage>(s, "GET", "/factors",
            { params: { category: opts.category, q: opts.q, limit: opts.limit ?? 1000 } }),
  // A run SCOPED to a reporting period, when one is given. Passing no period was the
  // whole of the cumulative-run defect: every run this client created spanned the entire
  // uploaded activity history, so a second year's upload produced a headline of exactly
  // 2.0x the true year-two figure. `reportingPeriodId` is undefined only for a
  // deliberate whole-history view, which the caller has to choose explicitly.
  run: (s: Settings, gwpSet: string, reportingPeriodId?: number) =>
    request(s, "POST", "/calculate/run",
            { params: { gwp_set: gwpSet, reporting_period_id: reportingPeriodId } }),
  reportingPeriods: (s: Settings, limit = 200): Promise<ItemsPage<ReportingPeriod>> =>
    request<ItemsPage<ReportingPeriod>>(s, "GET", "/reporting_periods",
                                        { params: { limit } }),
  createReportingPeriod: (s: Settings, label: string,
                          startDate: string, endDate: string): Promise<ReportingPeriod> =>
    request<ReportingPeriod>(s, "POST", "/reporting_periods",
            { params: { label, start_date: startDate, end_date: endDate } }),
  runs: (s: Settings, limit = 100): Promise<RunsPage> =>
    request<RunsPage>(s, "GET", "/runs", { params: { limit } }),
  // How many activity records this organisation holds: one row's page, for its count.
  activityCount: (s: Settings): Promise<number> =>
    request<ItemsPage>(s, "GET", "/activities", { params: { limit: 1 } }).then((p) => p.total_matched),
  // Newest first by id, voided rows included: all of them, or those every part of `only`
  // picks, which `total_matched` then counts.
  activities: (s: Settings, limit = 100, offset = 0, only: ActivityFilter = {}) =>
    request<ItemsPage<Activity>>(s, "GET", "/activities", { params: { limit, offset, ...only } }),
  // Final. `reason` is required, and goes in the JSON body: the API refuses it in the URL.
  voidActivity: (s: Settings, id: number, reason: string) =>
    request<VoidActivityResult>(s, "POST", `/activities/${id}/void`, { json: { reason } }),
  seedDemo: (s: Settings) => request(s, "POST", "/demo/seed"),
  sectors: (s: Settings) => request(s, "GET", "/sectors"),
  // The sector card passes only what it means to write, and "" for a list answered
  // "none" (unlisted, no jurisdiction): dropped, the save sent nothing for it.
  setProfile: (s: Settings, params: Record<string, string | number | undefined>) =>
    request(s, "POST", "/organisations/profile", { params, keepEmpty: true }),
  applicability: (s: Settings) => request(s, "GET", "/applicability"),
  applicabilityVocab: (s: Settings) => request(s, "GET", "/applicability/vocabulary"),
  summary: (s: Settings, runId?: number) =>
    request(s, "GET", "/results/summary", { params: { run_id: runId } }),
  // Returns { run, exclusions, page, line_items }. Paginated: this response was
  // unbounded and reached 65.5 MB on a large run.
  lineage: (s: Settings, runId: number, limit = 200,
            offset = 0): Promise<LineagePage> =>
    request<LineagePage>(s, "GET", `/runs/${runId}/lineage`,
                         { params: { limit, offset } }),
  // Generic disclosure-report fetch: the report registry in Reports.tsx supplies the
  // endpoint path and its query params, so a new framework is one registry entry, not a
  // new client method. Every report endpoint is org-scoped by the API key. `json` carries
  // a report's NARRATIVE inputs (frameworks.ts `narrative`, `reportRequests`), which the
  // API refuses in the URL; given, the same path is POSTed with them in the body. Passed
  // undefined, a GET. Required, so a caller cannot drop the narrative by leaving it off.
  report: (s: Settings, path: string,
           params: Record<string, string | number | undefined>, json: object | undefined) =>
    request(s, json ? "POST" : "GET", path, { params, json }),
  compliance: (s: Settings, key: string,
               params: Record<string, string | number | undefined>,
               json: object | undefined) =>
    request(s, json ? "POST" : "GET", `/compliance/${key}`, { params, json }),
  // This organisation's OWN chart-of-accounts crosswalks: EVERY version, following
  // next_offset through the generic `items` envelope (newest first by id, at most 500 a
  // page, no row counts). Which version answers an unpinned hop is decided over the whole
  // set, so one page is not enough, and an organisation holds few versions.
  allOwnCrosswalks: async (s: Settings): Promise<OwnCrosswalk[]> => {
    const out: OwnCrosswalk[] = [];
    let offset = 0;
    for (;;) {
      const p = await request<ItemsPage<OwnCrosswalk>>(s, "GET", "/crosswalks/own",
                                                       { params: { limit: 500, offset } });
      out.push(...p.items);
      if (!p.has_more || p.next_offset == null || p.next_offset <= offset) return out;
      offset = p.next_offset;
    }
  },
  ownCrosswalk: (s: Settings, id: number, limit = 100,
                 offset = 0): Promise<OwnCrosswalkView> =>
    request<OwnCrosswalkView>(s, "GET", `/crosswalks/own/${id}`, { params: { limit, offset } }),
  // from_scheme is not a choice: an organisation registers only its chart of accounts.
  // The schemes and version are codes and go in the URL. `source` (who prepared the
  // mapping), `licence` and `url` go in the JSON body: the API refuses them in the URL,
  // which access logs keep.
  registerOwnCrosswalk: (s: Settings, p: { to_scheme: string; source: string;
                         table_version: string; licence?: string; url?: string }) =>
    request<RegisterCrosswalkResult>(s, "POST", "/crosswalks/own", {
      params: { from_scheme: "CHART_OF_ACCOUNTS", to_scheme: p.to_scheme,
                table_version: p.table_version },
      json: { source: p.source, licence: p.licence, url: p.url },
    }),
  // All or nothing: a 400 names every bad row in `error.context.bad_rows`.
  addOwnCrosswalkRows: (s: Settings, id: number, rows: CrosswalkRowInput[]) =>
    request<AddCrosswalkRowsResult>(s, "POST", `/crosswalks/own/${id}/mappings`,
                                    { json: rows }),
  // `reason` is required and recorded with who retired it and when. It is narrative, so
  // it goes in the JSON body: the API refuses it in the URL, which access logs keep.
  retireOwnCrosswalk: (s: Settings, id: number, reason: string) =>
    request<RetireCrosswalkResult>(s, "POST", `/crosswalks/own/${id}/retire`,
                                   { json: { reason } }),
  // The operations inside the organisational boundary, newest first, withdrawn ones too.
  entities: (s: Settings, limit = 100, offset = 0) =>
    request<ItemsPage<Entity>>(s, "GET", "/entities", { params: { limit, offset } }),
  entityHistory: (s: Settings, id: number) =>
    request<EntityHistory>(s, "GET", `/entities/${id}/history`),
  // The facts go in the URL; the two reasons are narrative, and go in the JSON body.
  declareEntity: (s: Settings, params: Record<string, string | undefined>,
                  json: { equity_share_basis?: string; control_rationale?: string }) =>
    request<{ id: number; name: string; note: string }>(s, "POST", "/entities", { params, json }),
  // Everything goes in the body: a URL cannot say null, which clears a fact.
  correctEntity: (s: Settings, id: number, fields: EntityFields, reason: string) =>
    request<EntityWriteResult>(s, "POST", `/entities/${id}/correct`,
                               { json: { ...fields, reason } }),
  // Final. Refused (409) while something live names the entity; `error.context` lists it.
  withdrawEntity: (s: Settings, id: number, reason: string) =>
    request<EntityWriteResult>(s, "POST", `/entities/${id}/withdraw`, { json: { reason } }),
  // Every live activity attributed to `from` now, moved to another entity, or to the
  // organisation itself (null).
  moveActivities: (s: Settings, from: number, to: number | null) =>
    request<MoveResult>(s, "POST", "/activities/entity",
                        { params: { from_entity_id: from, ...towards(to) } }),
  // These and no other, wherever each is by then: a row somebody else moved meanwhile goes
  // where the last person asked. All or nothing: one voided refuses them all.
  moveTheseActivities: (s: Settings, ids: number[], to: number | null) =>
    request<MoveResult>(s, "POST", "/activities/entity",
                        { params: { activity_ids: ids.join(","), ...towards(to) } }),
  // Final. Refused (409) while a live record reverses it; `error.context.reversed_by`.
  voidRemoval: (s: Settings, id: number, reason: string) =>
    request<{ removal: { id: number }; runs_that_froze_it: number[]; note: string }>(
      s, "POST", `/removals/${id}/void`, { json: { reason } }),
  // The entity a meter is registered for, null for none. Its other facts are untouched.
  moveMeter: (s: Settings, id: number, to: number | null, reason: string) =>
    request<HeldMeter>(s, "POST", `/hourly/meters/${id}/correct`,
                       { json: { entity_id: to, reason } }),
  // Final. For a meter registered in error.
  withdrawMeter: (s: Settings, id: number, reason: string) =>
    request<HeldMeter & { note: string }>(s, "POST", `/hourly/meters/${id}/withdraw`,
                                          { json: { reason } }),
  // Who this credential is and whether it may write: a READ, callable by any credential.
  me: (s: Settings): Promise<Me> => request<Me>(s, "GET", "/me"),
  // Server-rendered CSV/PDF download. Returns a Blob (not JSON), so it bypasses `request`.
  // `json`, as for `report`: a report's narrative inputs, POSTed in the body.
  exportReport: async (s: Settings, key: string,
                       params: Record<string, string | number | undefined>,
                       json: object | undefined): Promise<Blob> => {
    const url = new URL(`${s.baseUrl}/export/${key}`);
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== "") url.searchParams.set(k, String(v));
    }
    const headers: Record<string, string> = s.apiKey ? { "X-API-Key": s.apiKey } : {};
    if (json) headers["Content-Type"] = "application/json";
    const res = await fetch(url.toString(), json
      ? { method: "POST", headers, body: JSON.stringify(json) } : { headers });
    if (!res.ok) {
      let msg = `${res.status}`;
      try { const j = JSON.parse(await res.text()); msg = j?.detail || msg; } catch { /* binary */ }
      throw failed(s, new ApiError(String(msg), res.status));
    }
    return res.blob();
  },
};
