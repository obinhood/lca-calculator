// Calls one exported function of a frontend .ts module, compiled by the project's own
// TypeScript, on JSON arguments, and prints what each call returned as JSON. For the pure
// helpers the pages use to decide what to SAY, so a pin can run the rule rather than read it.
//
//   node tests/spa_call.mjs '<plan>'
//   plan = { module: "api", fn: "runPeriodLabel", calls: [[arg, ...], ...], record? }
// The module is loaded on its own, so it may import types but no values. `fn` may name a
// method of an export ("api.setProfile"), and a call that returns a promise is awaited.
// With `record: true`, fetch records every request the calls send once the platform's own
// Request has accepted it, answers each "{}", and what is printed is { returned, sent }.
import { createRequire } from "node:module";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const plan = JSON.parse(process.argv[2]);
const frontend = join(dirname(fileURLToPath(import.meta.url)), "..", "frontend");
const ts = createRequire(join(frontend, "package.json"))("typescript");
const dir = mkdtempSync(join(tmpdir(), "spa-call-"));
const sent = [];
if (plan.record) {
  globalThis.fetch = async (input, init) => {
    const req = new Request(input, init);
    sent.push({ method: req.method, url: req.url, headers: Object.fromEntries(req.headers),
                body: req.body === null ? null : await req.text() });
    return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
  };
}

try {
  const source = readFileSync(join(frontend, "src", `${plan.module}.ts`), "utf8");
  const js = ts.transpileModule(source, {
    fileName: `${plan.module}.ts`,
    compilerOptions: { module: ts.ModuleKind.ES2020, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  if (/^\s*import\b/m.test(js)) throw new Error(`${plan.module}.ts imports a value at run time`);
  const file = join(dir, `${plan.module}.mjs`);
  writeFileSync(file, js);
  const mod = await import(pathToFileURL(file).href);
  const [owner, fn] = plan.fn.split(".").reduce(
    ([, at], name) => [at, at?.[name]], [undefined, mod]);
  if (typeof fn !== "function") throw new Error(`${plan.module}.ts exports no ${plan.fn}`);
  const returned = [];
  for (const args of plan.calls) returned.push(await fn.apply(owner, args));
  process.stdout.write(JSON.stringify(plan.record ? { returned, sent } : returned));
} finally {
  rmSync(dir, { recursive: true, force: true });
}
