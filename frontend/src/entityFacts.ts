// What a reporting entity states, in the words the app uses for it, and the rules that turn
// a form into a request. No component and no request in here, so each rule can be run alone.
import type { EntityFacts, EntityFields } from "./api";

export type FactKey = keyof EntityFacts;
export type EntityForm = Record<FactKey, string>;
type Kind = "text" | "long" | "percent" | "yesno" | "category";

// The categories POST /entities accepts (`ACCOUNTING_CATEGORIES` in app/services/boundary.py).
// No endpoint serves that list, so it is mirrored here. If the two ever drift, the server's
// refusal names the accepted set.
export const CATEGORIES: [string, string][] = [
  ["subsidiary", "Subsidiary"],
  ["joint_venture_incorporated", "Incorporated joint venture"],
  ["joint_operation", "Joint operation"],
  ["associate", "Associate"],
  ["fixed_asset_investment", "Fixed asset investment"],
  ["franchise", "Franchise"],
  ["lease_finance", "Finance lease"],
  ["lease_operating", "Operating lease"],
];

export const FACTS: { key: FactKey; label: string; kind: Kind; hint?: string }[] = [
  { key: "name", label: "Name", kind: "text" },
  { key: "entity_ref", label: "Your reference", kind: "text",
    hint: "Your own group or ERP code" },
  { key: "accounting_category", label: "Category", kind: "category" },
  { key: "equity_share_pct", label: "Equity share", kind: "percent",
    hint: "In percent: your economic interest in it" },
  { key: "financial_control", label: "Financial control", kind: "yesno" },
  { key: "joint_financial_control", label: "Joint financial control", kind: "yesno" },
  { key: "operational_control", label: "Operational control", kind: "yesno" },
  { key: "in_consolidated_accounting_group", label: "In your consolidated accounts",
    kind: "yesno" },
  { key: "effective_from", label: "First day included", kind: "text", hint: "YYYY-MM-DD" },
  { key: "effective_to", label: "Last day included", kind: "text", hint: "YYYY-MM-DD" },
  { key: "equity_share_basis", label: "Basis for the equity share", kind: "long" },
  { key: "control_rationale", label: "Reason for the control answers", kind: "long" },
];

export const NOT_STATED = "not stated";
const factOf = (key: string) => FACTS.find((f) => f.key === key);
export const factLabel = (key: string): string => factOf(key)?.label ?? key;

/** One fact in words. A fact nobody stated is "not stated", never "No". */
export const factText = (key: string, value: unknown): string => {
  if (value === null || value === undefined || value === "") return NOT_STATED;
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (key === "equity_share_pct" && typeof value === "number") return `${value}%`;
  if (key === "accounting_category") {
    return CATEGORIES.find(([k]) => k === value)?.[1] ?? String(value);
  }
  return typeof value === "object" ? JSON.stringify(value) : String(value);
};

/** An entity as the form holds it, or a blank form. "" is "not stated". */
export const formOf = (e: Partial<EntityFacts> | null): EntityForm =>
  Object.fromEntries(FACTS.map(({ key }) => {
    const v = e?.[key];
    return [key, v === null || v === undefined ? ""
      : typeof v === "boolean" ? (v ? "yes" : "no") : String(v)];
  })) as EntityForm;

// What a typed fact is sent as. The share is in percent, so "40%" is 40. One that is no
// number ("forty") is sent as typed, so the server refuses it: as NaN it would become null
// in JSON, and clear the stored share.
const valueOf = (key: FactKey, typed: string): string | number | boolean | null => {
  const t = typed.trim();
  if (t === "") return null;
  if (factOf(key)?.kind === "yesno") return t === "yes";
  if (key === "equity_share_pct") {
    const n = t.replace(/\s*%$/, "");
    return /^-?(\d+\.?\d*|\.\d+)$/.test(n) ? Number(n) : t;
  }
  return t;
};

/** ONLY the facts the form changed, each as it would be stored; null clears one. */
export const changedFacts = (e: EntityFacts, form: EntityForm): EntityFields => {
  const was = formOf(e);
  return Object.fromEntries(FACTS.map(({ key }) => [key, valueOf(key, form[key])] as const)
    .filter(([key, now]) => form[key] !== was[key] && now !== e[key])) as EntityFields;
};

/** POST /entities as the API takes it: the facts in the URL, the two reasons in the body.
 *  A fact left blank is not sent, so it is stored as not stated. */
export const declaration = (form: EntityForm) => {
  const sent: Record<string, string> = Object.fromEntries(
    FACTS.map(({ key }) => [key, valueOf(key, form[key])] as const)
      .filter(([, v]) => v !== null).map(([key, v]) => [key, String(v)]));
  const { equity_share_basis, control_rationale, ...params } = sent;
  return { params, json: { equity_share_basis, control_rationale } };
};
