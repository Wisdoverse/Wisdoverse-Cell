// @vitest-environment node
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, it } from "vitest";
import { overrides } from "../../package.json";

it("selects only matching source-map artifacts through the Next.js Sentry plugin", async () => {
  const requireFromFrontend = createRequire(import.meta.url);
  const requireFromSentry = createRequire(requireFromFrontend.resolve("@sentry/nextjs/package.json"));
  const requireFromPlugin = createRequire(requireFromSentry.resolve("@sentry/bundler-plugins/core"));
  const selector = `@sentry/bundler-plugins@${requireFromSentry("@sentry/bundler-plugins/package.json").version}`;
  expect(overrides).toHaveProperty([selector, "glob"], requireFromPlugin("glob/package.json").version);
  const { globFiles } = requireFromSentry("@sentry/bundler-plugins/core");
  const root = await mkdtemp(join(tmpdir(), "sentry-artifacts-"));

  try {
    for (const folder of [root, join(root, "nested")]) {
      await mkdir(join(folder, "directory.map"), { recursive: true });
      for (const name of ["app.js", "app.js.map", "ignored.js.map", "app.css"]) {
        await writeFile(join(folder, name), "");
      }
    }
    const matches = await globFiles(["/**/*.js", "/**/*.map"], {
      root,
      ignore: ["/**/ignored.js.map"],
    });
    expect(new Set(matches)).toEqual(
      new Set([
        join(root, "app.js"),
        join(root, "app.js.map"),
        join(root, "nested", "app.js"),
        join(root, "nested", "app.js.map"),
      ]),
    );
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
