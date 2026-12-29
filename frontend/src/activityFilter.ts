// Which activities the Activities page asks for: the form's words, and what they send.
import type { ActivityFilter } from "./api";

/** What an activity's match with a factor can be (services/activity_filters.py lists them). */
export const MATCHES: [string, string][] = [
  ["unmapped", "No factor matched"],
  ["auto", "Matched automatically"],
  ["needs_review", "Waiting for review"],
  ["approved", "Match approved by a reviewer"],
  ["overridden", "Factor chosen by a reviewer"],
];
/** A row stored with no status is unmatched, as the API counts it. */
export const matchText = (status: string | null) =>
  MATCHES.find(([k]) => k === (status ?? "unmapped"))?.[1] ?? String(status);

/** The filter as typed. `whose`: "org" for the organisation itself, or an entity's id. */
export type FilterForm = {
  whose: string; category: string; source_file: string; date_from: string; date_to: string;
  mapping_status: string;
};
export const NO_FILTER: FilterForm = {
  whose: "", category: "", source_file: "", date_from: "", date_to: "", mapping_status: "",
};

/** What the form asks the API for: each field left blank narrows nothing and is not sent.
 *  Every other value goes as typed, for the server to refuse one it cannot read. */
export function filterOf({ whose, ...rest }: FilterForm): ActivityFilter {
  const said = Object.fromEntries(Object.entries(rest).filter(([, v]) => v.trim() !== ""));
  return { ...(whose === "" ? {} : whose === "org" ? { to_organisation: true }
    : { entity_id: Number(whose) }), ...said };
}

/** Whether it narrows the list at all: by what is sent, for blanks alone are no filter. */
export const narrows = (f: FilterForm) => Object.keys(filterOf(f)).length > 0;
