// How the app names records: an activity's quantity, an activity in a line, any by their ids.
import type { Activity } from "./api";

/** A quantity as recorded, every digit of it, its thousands grouped: 100,000 beside 10,000
 *  is easier to see than 100000. null for one that is not stated. */
export const amount = (a: Pick<Activity, "quantity" | "unit">) =>
  a.quantity === null ? null
    : `${a.quantity.toLocaleString(undefined, { maximumFractionDigits: 20 })} ${a.unit ?? ""}`.trim();

/** One activity in a line: enough to know which row is meant once it is out of sight. */
export const activityLine = (a: Pick<Activity, "category" | "subcategory" | "date" |
                                     "quantity" | "unit">) =>
  [amount(a),
   a.category && a.category + (a.subcategory ? `/${a.subcategory}` : ""), a.date]
    .filter(Boolean).join(", ");

/** Records by their ids: #4, #7. */
export const ids = (list: number[]) => list.map((i) => `#${i}`).join(", ");
