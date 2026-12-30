// @vitest-environment node
import { expect, it } from "vitest";
import lockfile from "../../package-lock.json";
import manifest from "../../package.json";

it("keeps the lockfile root dependency requests in sync with the manifest", () => {
  expect(lockfile.packages[""].dependencies).toEqual(manifest.dependencies);
  expect(lockfile.packages[""].devDependencies).toEqual(manifest.devDependencies);
});

it("targets a locked parent dependency or peer for every nested override", () => {
  const packages: Record<string, {
    version: string;
    dependencies?: Record<string, string>;
    peerDependencies?: Record<string, string>;
  } | undefined> = lockfile.packages;

  for (const [selector, overrides] of Object.entries(manifest.overrides)) {
    if (typeof overrides !== "object") continue;

    // shortcut: direct parents and exact versions, extend for ranges or nested parents.
    const versionStart = selector.indexOf("@", 1);
    const name = versionStart < 0 ? selector : selector.slice(0, versionStart);
    const parent = packages[`node_modules/${name}`];
    const version = versionStart < 0 ? expect.any(String) : selector.slice(versionStart + 1);
    expect(parent?.version, `Locked parent ${selector}`).toEqual(version);

    const requests = { ...parent?.dependencies, ...parent?.peerDependencies };
    for (const dependency of Object.keys(overrides)) {
      expect(Object.hasOwn(requests, dependency), `${selector} -> ${dependency}`).toBe(true);
    }
  }
});
