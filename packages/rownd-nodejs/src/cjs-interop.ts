/**
 * Unwraps the default export of a transpiled CommonJS module such as supertokens-node's
 * internal `lib/build/...` files (`exports.__esModule = true; exports.default = X`).
 *
 * The CJS build (and bundlers) honour `__esModule` and hand us `X`. Native Node ESM ignores
 * `__esModule` and binds the default import to the whole `module.exports`, so `X` is at
 * `.default`. Only use this for deep imports with no public entry point; prefer public
 * supertokens-node exports, which already work under both loaders.
 */
export function cjsDefaultExport<T>(value: T | { __esModule?: boolean; default: T }): T {
  if (value !== null && typeof value === "object" && "__esModule" in value && "default" in value) {
    return value.default;
  }
  return value as T;
}
