// The Reports page's report requests, built and sent by the page's own code.
//
// Runs frontend/src/frameworks.ts (`reportRequests`: which input goes in which query
// string, and which in the body) and frontend/src/api.ts (`report`, `compliance` and
// `exportReport`: how each request is sent), compiled by the project's own TypeScript,
// against a fetch that records every request once the platform's own Request has
// accepted it (a GET with a body throws there, as in a browser). No DOM and no server:
// tests/test_spa_report_requests.py judges what is recorded, against the API. The calls
// below are the ones Reports.tsx makes, with the same arguments, in the same order.
//
//   node tests/spa_report_requests.mjs '<plan>'
//   plan = { baseUrl, apiKey, runId?, assessmentId?, cases: "*" | [{ key, vals, runId? }] }
// A case's vals override the form's defaults, as a person typing into the form does.
// "*" is every report in the registry with every input filled with "<key>.<input>".
import { createRequire } from "node:module";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const plan = JSON.parse(process.argv[2]);
const frontend = join(dirname(fileURLToPath(import.meta.url)), "..", "frontend");
const ts = createRequire(join(frontend, "package.json"))("typescript");
const dir = mkdtempSync(join(tmpdir(), "spa-report-requests-"));

async function load(name) {
  const source = readFileSync(join(frontend, "src", `${name}.ts`), "utf8");
  const js = ts.transpileModule(source, {
    fileName: `${name}.ts`,
    compilerOptions: { module: ts.ModuleKind.ES2020, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  // Each file is loaded on its own, so an import that survives compilation (a value, not
  // a type) would not resolve here. Say so, rather than fail somewhere less obvious.
  if (/^\s*import\b/m.test(js)) throw new Error(`${name}.ts imports a value at run time`);
  const file = join(dir, `${name}.mjs`);
  writeFileSync(file, js);
  return import(pathToFileURL(file).href);
}

const sent = [];
globalThis.fetch = async (input, init) => {
  const req = new Request(input, init);
  sent.push({ method: req.method, url: req.url, headers: Object.fromEntries(req.headers),
              body: req.body === null ? null : await req.text() });
  return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
};

try {
  const { FRAMEWORKS, reportRequests } = await load("frameworks");
  const { api } = await load("api");
  const s = { baseUrl: plan.baseUrl, apiKey: plan.apiKey };
  const cases = plan.cases === "*"
    ? FRAMEWORKS.map((fw) => ({
        key: fw.key,
        vals: Object.fromEntries(fw.params.map((p) => [p.name, `${fw.key}.${p.name}`])) }))
    : plan.cases;
  const out = [];
  for (const c of cases) {
    const fw = FRAMEWORKS.find((f) => f.key === c.key);
    if (!fw) throw new Error(`${c.key} is not in the SPA's report registry`);
    const vals = { ...Object.fromEntries(fw.params.map((p) => [p.name, p.def])), ...c.vals };
    const calls = [];
    const call = async (action, send) => {
      const from = sent.length;
      let error = null;
      try { await send(); } catch (e) { error = String(e?.message ?? e); }
      calls.push({ action, error, requests: sent.slice(from) });
    };
    // Generate: the report, then its checklist. Then the CSV and PDF buttons.
    const rq = reportRequests(fw, vals, c.runId ?? plan.runId, plan.assessmentId ?? "");
    await call("report", () => api.report(s, rq.path, rq.report, rq.json));
    if (fw.hasChecklist !== false) {
      await call("compliance", () => api.compliance(s, fw.key, rq.compliance, rq.json));
    }
    if (fw.exportable !== false) {
      for (const format of ["csv", "pdf"]) {
        await call(`export.${format}`,
                   () => api.exportReport(s, fw.key, { format, ...rq.export }, rq.json));
      }
    }
    // `choices`: the inputs the form offers as a fixed choice (a select), with the choices.
    const choices = Object.fromEntries(fw.params.filter((p) => p.options)
                                         .map((p) => [p.name, p.options]));
    out.push({ key: fw.key, path: fw.path, params: fw.params.map((p) => p.name), choices,
               vals, calls });
  }
  process.stdout.write(JSON.stringify(out));
} finally {
  rmSync(dir, { recursive: true, force: true });
}
