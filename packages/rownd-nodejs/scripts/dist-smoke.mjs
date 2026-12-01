// Loads the built package in fresh Node processes through both entry points and initializes it.
// Vitest and the CJS build both apply bundler interop that native Node ESM does not, so ESM-only
// load failures (e.g. default-importing a transpiled CJS module) are invisible to unit tests.
import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const packageDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");

const check = `
  const { default: SuperTokens, Error: SuperTokensError } = st;
  SuperTokens.init({
    supertokens: { connectionURI: "http://localhost:1" },
    appInfo: { appName: "dist smoke", apiDomain: "http://localhost:3001", websiteDomain: "http://localhost:3000" },
    recipeList: [session.default.init(), metadata.default.init(), passwordless.default.init({ contactMethod: "EMAIL", flowType: "MAGIC_LINK" })],
    experimental: { plugins: [plugin.init({ rowndAppKey: "key", rowndAppSecret: "secret", rowndJwtAudience: "app:smoke" })] },
  });
  const error = new plugin.DisconnectedSignInMethodError("SIGN_IN_METHOD_DISCONNECTED");
  if (!(error instanceof SuperTokensError) || !SuperTokensError.isErrorFromSuperTokens(error) || error.type !== SuperTokensError.BAD_INPUT_ERROR) {
    throw new Error("DisconnectedSignInMethodError is not supertokens-node's own Error class");
  }
  // Init leaves background handles open; exit once the checks pass.
  process.exit(0);
`;

const loaders = {
  esm: {
    args: ["--input-type=module", "-e", `
      const st = await import("supertokens-node");
      const session = await import("supertokens-node/recipe/session");
      const metadata = await import("supertokens-node/recipe/usermetadata");
      const passwordless = await import("supertokens-node/recipe/passwordless");
      const plugin = await import(${JSON.stringify(resolve(packageDir, "dist/index.mjs"))});
      ${check}
    `],
  },
  cjs: {
    args: ["-e", `
      const st = { default: require("supertokens-node"), Error: require("supertokens-node").Error };
      const session = { default: require("supertokens-node/recipe/session") };
      const metadata = { default: require("supertokens-node/recipe/usermetadata") };
      const passwordless = { default: require("supertokens-node/recipe/passwordless") };
      const plugin = require(${JSON.stringify(resolve(packageDir, "dist/index.js"))});
      ${check}
    `],
  },
};

let failed = false;
for (const [format, { args }] of Object.entries(loaders)) {
  const result = spawnSync(process.execPath, args, { cwd: packageDir, encoding: "utf8", timeout: 30_000 });
  if (result.status === 0) {
    console.log(`dist smoke: ${format} ok`);
  } else {
    failed = true;
    console.error(`dist smoke: ${format} failed${result.error ? ` (${result.error.message})` : ""}\n${result.stderr || result.stdout}`);
  }
}
process.exit(failed ? 1 : 0);
