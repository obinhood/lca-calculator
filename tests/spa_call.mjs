// Calls one exported function of a frontend .ts module, compiled by the project's own
// TypeScript, on JSON arguments, and prints what each call returned as JSON. For the pure
// helpers the pages use to decide what to SAY, so a pin can run the rule rather than read it.
//
//   node tests/spa_call.mjs '<plan>'
//   plan = { module: "api", fn: "runPeriodLabel", calls: [[arg, ...], ...] }
// The module is loaded on its own, so it may import types but no values.
import { createRequire } from "node:module";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const plan = JSON.parse(process.argv[2]);
const frontend = join(dirname(fileURLToPath(import.meta.url)), "..", "frontend");
const ts = createRequire(join(frontend, "package.json"))("typescript");
const dir = mkdtempSync(join(tmpdir(), "spa-call-"));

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
  if (typeof mod[plan.fn] !== "function") throw new Error(`${plan.module}.ts exports no ${plan.fn}`);
  process.stdout.write(JSON.stringify(plan.calls.map((args) => mod[plan.fn](...args))));
} finally {
  rmSync(dir, { recursive: true, force: true });
}
