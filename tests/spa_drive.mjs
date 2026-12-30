// Drives a page of the app in node: the real components, their effects included, on a
// document just large enough for React, with every request held until the script answers it.
// For what only happens after a press: which answer wins, what is offered next, where the
// focus is. What it looks like, and where it is on the screen, is looked at in a browser.
//
//   node tests/spa_drive.mjs '<plan>'
//   plan = { script }     the body of an async function; what it returns is printed as JSON
// The script may use everything in `tools`, below.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// --- The document -------------------------------------------------------------------------
class N {
  constructor(nodeType, nodeName) {
    Object.assign(this, { nodeType, nodeName, childNodes: [], parentNode: null, on: {} });
  }
  get ownerDocument() { return document; }
  get firstChild() { return this.childNodes[0] ?? null; }
  get lastChild() { return this.childNodes.at(-1) ?? null; }
  beside(by) { const all = this.parentNode?.childNodes; return all?.[all.indexOf(this) + by] ?? null; }
  get nextSibling() { return this.beside(1); }
  get previousSibling() { return this.beside(-1); }
  insertBefore(node, before) {
    node.parentNode?.removeChild(node);
    node.parentNode = this;
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : Infinity, 0, node);
    return node;
  }
  appendChild(node) { return this.insertBefore(node, null); }
  removeChild(node) {
    this.childNodes.splice(this.childNodes.indexOf(node), 1);
    node.parentNode = null;
    return node;
  }
  contains(node) { for (; node; node = node.parentNode) if (node === this) return true; return false; }
  addEventListener(type, run, how) { (this.on[type] ??= []).push([run, !!(how?.capture ?? how)]); }
  removeEventListener() {}
  get textContent() {
    return this.nodeType === 3 ? this.nodeValue : this.childNodes.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    if (this.nodeType === 3) { this.nodeValue = v; return; }
    this.childNodes = [];
    if (v !== "") this.appendChild(document.createTextNode(v));
  }
}

const did = { focused: [], scrolled: [] };
class El extends N {
  constructor(tag) {
    super(1, tag.toUpperCase());
    Object.assign(this, { tagName: this.nodeName, localName: tag, attrs: {}, typed: "", on_: false,
                          selected: false, style: { setProperty() {} },
                          namespaceURI: "http://www.w3.org/1999/xhtml" });
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  all(is) { return this.childNodes.flatMap((c) => (c.nodeType === 1 ? [...(is(c) ? [c] : []), ...c.all(is)] : [])); }
  get options() { return this.all((e) => e.localName === "option"); }
  get value() {
    if (this.localName === "option") return this.attrs.value ?? this.textContent;
    if (this.localName !== "select") return this.typed;
    return (this.options.find((o) => o.selected) ?? this.options[0])?.value ?? "";
  }
  set value(v) { if (this.localName === "option") this.attrs.value = String(v); else this.typed = String(v); }
  get type() { return this.attrs.type ?? ({ input: "text", button: "submit", select: "select-one" }[this.localName] ?? this.localName); }
  set type(v) { this.attrs.type = String(v); }
  get className() { return this.attrs.class ?? ""; }
  set className(v) { this.attrs.class = v; }
  get checked() { return this.on_; }
  set checked(v) { this.on_ = !!v; }
  get disabled() { return "disabled" in this.attrs; }
  closest(sel) {
    const is = (e) => (sel[0] === "." ? e.className?.split(" ").includes(sel.slice(1)) : e.localName === sel);
    for (let e = this; e; e = e.parentNode) if (is(e)) return e;
    return null;
  }
  focus(how) {
    const takes = ["button", "input", "select", "textarea"].includes(this.localName) || "tabindex" in this.attrs;
    if (this.disabled || !takes || !document.contains(this)) return;
    focused = this;
    did.focused.push([said(this), how?.preventScroll === true]);
  }
  blur() {}
  /** Nothing has a place here: a script that needs one gives it (`el.getBoundingClientRect`). */
  getBoundingClientRect() { return { top: 0, bottom: 0 }; }
  get isConnected() { return document.contains(this); }
  querySelector(sel) { return this.all((e) => e.className.split(" ").includes(sel.slice(1)))[0] ?? null; }
  scrollIntoView(how) { did.scrolled.push([said(this), how.block, this.style.scrollMarginTop ?? null]); }
}
const said = (el) => (el.attrs["aria-label"] ?? el.textContent).replace(/\s+/g, " ").trim();

let focused = null;
const document = new N(9, "#document");
Object.assign(document, {
  createElement: (t) => new El(t), createElementNS: (_, t) => new El(t),
  createTextNode: (v) => Object.assign(new N(3, "#text"), { nodeValue: String(v) }),
  createComment: () => new N(8, "#comment"),
  querySelector: (sel) => document.body.querySelector(sel),
  body: new El("body"), oninput: null, defaultView: globalThis,
});
// As in a browser: what is gone or disabled does not keep the focus, the page itself has it.
Object.defineProperty(document, "activeElement", {
  get: () => (focused && document.contains(focused) && !focused.disabled ? focused : document.body) });
document.documentElement = document.appendChild(new El("html"));
document.documentElement.appendChild(document.body);
const header = document.body.appendChild(new El("header")), root = document.body.appendChild(new El("div"));
Object.assign(header, { className: "topbar", offsetHeight: 81 });
Object.assign(globalThis, {
  window: globalThis, document, Element: El, HTMLElement: El, HTMLIFrameElement: class {},
  getSelection: () => null, scrollBy: (_, y) => did.scrolled.push(["by", y]), scrollTo: () => did.scrolled.push(["to the top of the page"]),
  addEventListener() {}, removeEventListener() {},
  location: { hash: "", pathname: "/", search: "", origin: "http://t" } });

// --- The app, and the requests it sends ------------------------------------------------------
const frontend = join(dirname(fileURLToPath(import.meta.url)), "..", "frontend");
const esbuild = createRequire(join(frontend, "package.json"))("esbuild");
const dir = mkdtempSync(join(tmpdir(), "spa-drive-"));
const sent = [], errors = [];
console.error = (...a) => errors.push(a.map(String).join(" ").slice(0, 300));
globalThis.fetch = (url, init = {}) => new Promise((ok, no) => {
  const u = new URL(url);
  sent.push({ method: init.method ?? "GET", path: u.pathname, query: Object.fromEntries(u.searchParams),
              body: init.body ?? null, ok, no, open: true });
});
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setTimeout(r, 0)); };
const waiting = (path, method = "GET") => sent.filter((c) => c.open && c.path === path && c.method === method);
const take = (path, method) => {
  const c = waiting(path, method)[0];
  if (!c) throw new Error(`nothing asked ${method ?? "GET"} ${path}; waiting: ` +
    sent.filter((x) => x.open).map((x) => `${x.method} ${x.path}`).join(", "));
  c.open = false;
  return c;
};
const fire = (target, type) => {
  const event = { type, target, srcElement: target, bubbles: true, cancelable: true, timeStamp: 1,
                  defaultPrevented: false, preventDefault() {}, stopPropagation() {} };
  for (const phase of [true, false])
    for (const [run, capture] of root.on[type] ?? []) if (capture === phase) run.call(root, event);
};
// React keeps its own setter on each field: what a user types goes past it, to the class's.
const put = (el, key, v) => Object.getOwnPropertyDescriptor(El.prototype, key).set.call(el, v);
const named = (name) => root.all((e) => ["button", "input"].includes(e.localName) && said(e) === name)[0];
const field = (label) => root.all((e) => e.localName === "label" && e.textContent.includes(label))
  .at(-1)?.all((e) => ["select", "input", "textarea"].includes(e.localName))[0];

const reply = async (path, method, json, status = 200) => {
  take(path, method).ok({ ok: status < 400, status, text: async () => JSON.stringify(json) });
  await settle();
};

const tools = {
  root, sent, errors, did, settle, waiting, field, said, named,
  text: (el = root) => el.textContent.replace(/\s+/g, " "),
  focus: () => (document.activeElement === document.body ? "the page" : said(document.activeElement)),
  /** null: not offered. */
  offered: (name) => { const e = named(name); return e ? !e.disabled : null; },
  /** Presses it as a mouse or a key does, which gives it the focus first. */
  press: async (name) => {
    const el = named(name);
    if (!el || el.disabled) throw new Error(`${el ? "disabled" : "no such button"}: ${name}`);
    el.focus();
    if (el.type === "checkbox") put(el, "checked", !el.checked);
    fire(el, "click");
    const form = el.type === "submit" && el.localName === "button" && el.closest("form");
    if (form) fire(form, "submit");
    await settle();
  },
  type: async (label, v) => {
    const el = field(label);
    if (!el || el.disabled) throw new Error(`${el ? "disabled" : "no such field"}: ${label}`);
    if (el.localName === "select") {
      if (!el.options.some((o) => o.value === String(v))) throw new Error(`no option ${v} in ${label}`);
      el.options.forEach((o) => { o.selected = o.value === String(v); });
    } else put(el, "value", v);
    fire(el, el.localName === "select" ? "change" : "input");
    await settle();
  },
  /** Answers the oldest read, and the oldest write, that waits at this path. */
  read: (path, json, status) => reply(path, "GET", json, status),
  wrote: (path, json, status) => reply(path, "POST", json, status),
  fail: async (path, method) => { take(path, method).no(new TypeError("Failed to fetch")); await settle(); },
  list: (items, total = items.length) => ({ items, total_matched: total, limit: 100, offset: 0,
                                            has_more: total > items.length, next_offset: null }),
  row: (id, o) => ({ id, date: "2025-01-01", category: "electricity", subcategory: null,
                     description: `row ${id}`, quantity: 1, unit: "kWh", geo: "GB", source_file: "a.csv",
                     entity_id: null, mapping_status: "auto", coverage_start: null, coverage_end: null,
                     voided_at: null, void_reason: null, voided_actor: null, ...o }),
  entity: (id, name, o) => ({ id, name, withdrawn_at: null, accounting_category: "subsidiary",
                              equity_share_pct: 40, ...o }),
};

try {
  const built = await esbuild.build({
    stdin: { resolveDir: frontend, loader: "js", contents: `
      export { createElement } from "react";
      export { createRoot } from "react-dom/client";
      export { default as Activities } from "./src/components/Activities";
      export { default as Dashboard } from "./src/components/Dashboard";
      export { default as Entities } from "./src/components/Entities";
      export { default as Reports } from "./src/components/Reports";
      export { warningsIn } from "./src/components/Warnings";` },
    bundle: true, format: "cjs", platform: "node", write: false, jsx: "automatic", logLevel: "error",
    loader: { ".css": "empty" }, define: { "process.env.NODE_ENV": '"development"' },
  });
  const file = join(dir, "app.cjs");
  writeFileSync(file, built.outputFiles[0].text);
  const app = createRequire(import.meta.url)(file);
  tools.app = app;
  let shown = null, version = 0;
  /** Opens a page as App does for a credential that may write; `null` leaves it. */
  tools.open = async (name) => {
    shown ??= app.createRoot(root);
    const props = () => ({
      key: name, version, meError: null, settings: { baseUrl: "http://t", apiKey: "k" },
      access: { mayWrite: true, mayAdminister: true, kind: "org_key", tokenId: null, role: null,
                scopes: "write", actor: "org_key" },
      runId: 5, hasRun: true, onSelectRun() {}, claimRun: () => 1,
      onRecheck() {}, go() {}, onChanged() { version += 1; render(); } });
    const render = () => shown.render(name && app.createElement(app[name], props()));
    render();
    await settle();
  };
  const script = new (async () => {}).constructor(...Object.keys(tools), JSON.parse(process.argv[2]).script);
  const out = await script(...Object.values(tools));
  if (errors.length) throw new Error(`React: ${errors[0]}`);
  process.stdout.write(JSON.stringify(out));
} finally {
  rmSync(dir, { recursive: true, force: true });
}
