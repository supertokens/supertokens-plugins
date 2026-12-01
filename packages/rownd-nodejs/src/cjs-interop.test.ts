import { createRequire } from "node:module";
import { describe, expect, it } from "vitest";
import { cjsDefaultExport } from "./cjs-interop";

const require = createRequire(import.meta.url);

describe("cjsDefaultExport", () => {
  // Native Node ESM binds a default import of a transpiled CJS file to its whole module.exports.
  const moduleExports = require("supertokens-node/lib/build/recipe/passwordless/recipe");

  it("unwraps module.exports as seen by a native ESM default import", () => {
    expect(cjsDefaultExport(moduleExports)).toBe(moduleExports.default);
    expect(typeof cjsDefaultExport(moduleExports).getInstanceOrThrowError).toBe("function");
  });

  it("returns an already-interop'd default export unchanged", () => {
    expect(cjsDefaultExport(moduleExports.default)).toBe(moduleExports.default);
  });

  it("leaves plain objects with a default key alone", () => {
    const value = { default: 1 };
    expect(cjsDefaultExport(value)).toBe(value);
  });
});
