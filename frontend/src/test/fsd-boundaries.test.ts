// @vitest-environment node
import { spawnSync } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, it } from "vitest";

it("accepts valid layer imports and reports only forbidden slice boundaries", async () => {
  const root = await mkdtemp(join(tmpdir(), "fsd-boundaries-"));
  const checker = fileURLToPath(new URL("../../scripts/check-fsd-boundaries.mjs", import.meta.url));
  const allowed: Record<string, string[]> = {
    app: ["app", "widgets", "shared"],
    widgets: ["widgets", "features", "entities", "shared"],
    features: ["features", "entities", "shared"],
    entities: ["entities", "shared"],
    shared: ["shared"],
  };
  const files: Record<string, string> = {
    "widgets/home/index.ts": 'import "./ui/card";',
    "widgets/home/ui/item.tsx": 'import "@/features/search/model/private";',
    "features/search/index.ts": 'export { search } from "./model/search";',
    "features/other/index.ts": 'export { search } from "../search/model/search";',
    "entities/item/load.ts": 'const load = () => import("@/widgets/home");',
    "entities/item/lazy.ts": 'const lazy = () => import(`@/features/search`);',
    "shared/types.ts": 'type Item = import("@/entities/item").Item;',
    "shared/import-assignment.ts": 'import type Home = require("@/widgets/home");',
    "shared/copy.ts": 'label("@/entities/item");',
    "shared/require.ts": 'const home = require("@/widgets/home");',
    "shared/computed.ts": 'const widget = "home"; const load = () => import(`@/widgets/${widget}`);',
    "widgets/home/lazy.ts": 'const load = () => import("@/features/search");',
  };
  const forbidden = [
    "src/widgets/home/ui/item.tsx",
    "src/features/other/index.ts",
    "src/entities/item/load.ts",
    "src/entities/item/lazy.ts",
    "src/shared/types.ts",
    "src/shared/import-assignment.ts",
  ];
  for (const [source, targets] of Object.entries(allowed)) {
    for (const target of Object.keys(allowed)) {
      const file = `${source}/sample/to-${target}.ts`;
      files[file] = `import "@/${target}/sample";`;
      if (!targets.includes(target)) forbidden.push(`src/${file}`);
    }
  }

  try {
    for (const [file, source] of Object.entries(files)) {
      const path = join(root, "src", file);
      await mkdir(dirname(path), { recursive: true });
      await writeFile(path, source);
    }

    const result = spawnSync(process.execPath, [checker], { cwd: root, encoding: "utf8" });
    const sources = [...result.stderr.matchAll(/^- (src\/[^:]+):/gm)].map((match) => match[1]);
    expect(result.status).toBe(1);
    expect(sources.sort()).toEqual(forbidden.sort());
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
