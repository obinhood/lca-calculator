// Renders one frontend component to HTML, once per set of JSON props, and prints the HTML of
// each as JSON. Bundled by the project's own esbuild with the project's React, so a pin can
// read what a page SAYS for a given state rather than its source.
//
//   node tests/spa_render.mjs '<plan>'
//   plan = { component: "components/Home", export?: "Named", renders: [props, ...] }
// `export` names a component other than the module's default one.
// A prop given as the string "<fn>" is a function that does nothing. The render is the
// first one only: effects do not run, so nothing is fetched and no state moves. It suits a
// page whose words are a function of its props.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const plan = JSON.parse(process.argv[2]);
const frontend = join(dirname(fileURLToPath(import.meta.url)), "..", "frontend");
const esbuild = createRequire(join(frontend, "package.json"))("esbuild");
const dir = mkdtempSync(join(tmpdir(), "spa-render-"));

try {
  const built = await esbuild.build({
    stdin: {
      contents: `import { createElement } from "react";
        import { renderToStaticMarkup } from "react-dom/server";
        import * as page from ${JSON.stringify(join(frontend, "src", plan.component))};
        const Page = page[${JSON.stringify(plan.export ?? "default")}];
        export const render = (props) => renderToStaticMarkup(createElement(Page, props));`,
      resolveDir: frontend, loader: "js",
    },
    bundle: true, format: "cjs", platform: "node", write: false, jsx: "automatic",
    loader: { ".css": "empty" }, logLevel: "error",
    define: { "process.env.NODE_ENV": '"production"' },
  });
  const file = join(dir, "render.cjs");
  writeFileSync(file, built.outputFiles[0].text);
  const { render } = createRequire(import.meta.url)(file);
  const noop = () => undefined;
  const props = (p) => Object.fromEntries(
    Object.entries(p).map(([k, v]) => [k, v === "<fn>" ? noop : v]));
  process.stdout.write(JSON.stringify(plan.renders.map((p) => render(props(p)))));
} finally {
  rmSync(dir, { recursive: true, force: true });
}
