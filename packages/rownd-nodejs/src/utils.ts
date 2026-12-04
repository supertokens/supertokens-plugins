import type {
  JSONObject,
  PluginRouteHandler,
  SuperTokensPublicConfig,
} from "supertokens-node/types";

import {
  HUB_LOGIN_PAGE_PATH,
  HUB_SHORT_LOGIN_PAGE_PATH,
  PUBLIC_TENANT_ID,
} from "./constants";
import {
  compactMagicLinkParams,
  parseLinkCapabilities,
  type MagicLinkCompaction,
} from "./compact-magic-link";
import { RowndPluginError } from "./errors";
import type { RowndPluginNormalisedConfig } from "./types";

type SuperTokensRequest = Parameters<PluginRouteHandler["handler"]>[0];
export type JsonRecord = JSONObject;
export type JsonValue = JsonRecord[string];

type SuperTokensUserContextWithCache = Record<string, unknown> & {
  _default?: {
    coreCallCache?: Record<string, unknown>;
    core_call_cache?: Record<string, unknown>;
  };
};

export const ROWND_OAUTH_LOGIN_CHALLENGE_PARAM = "rownd_oauth_login_challenge";

export function createDerivedUserContext<T extends Record<PropertyKey, any>>(
  userContext: T,
  values: Record<PropertyKey, unknown>,
): T {
  const derivedContext = Object.create(Object.getPrototypeOf(userContext));
  for (const key of Reflect.ownKeys(userContext)) {
    if (key === "_default") continue;
    Object.defineProperty(derivedContext, key, {
      configurable: true,
      enumerable:
        Object.getOwnPropertyDescriptor(userContext, key)?.enumerable ?? true,
      value: Reflect.get(userContext, key),
      writable: true,
    });
  }
  for (const key of Reflect.ownKeys(values)) {
    if (key === "_default") continue;
    Object.defineProperty(derivedContext, key, {
      configurable: true,
      enumerable: true,
      value: Reflect.get(values, key),
      writable: true,
    });
  }
  Object.defineProperty(derivedContext, "_default", {
    configurable: true,
    enumerable: Object.prototype.propertyIsEnumerable.call(
      userContext,
      "_default",
    ),
    get: () => Reflect.get(userContext, "_default"),
    set: (value) => {
      if (
        !Reflect.set(userContext, "_default", value) ||
        Reflect.get(userContext, "_default") !== value
      ) {
        throw new TypeError("Unable to update parent userContext._default");
      }
    },
  });
  return derivedContext;
}

export function clearSuperTokensCoreCallCache(
  userContext: Record<string, unknown>,
) {
  const defaultContext = (userContext as SuperTokensUserContextWithCache)
    ._default;
  if (defaultContext?.coreCallCache) {
    defaultContext.coreCallCache = {};
  }
  if (defaultContext?.core_call_cache) {
    defaultContext.core_call_cache = {};
  }
}

// Reads through the returned context reach Core without discarding the
// parent's Core-call cache. Its SDK state is detached from the parent.
export function createUncachedUserContext<T extends Record<PropertyKey, any>>(userContext: T): T {
  const context = createDerivedUserContext(userContext, {});
  const defaults = { ...(userContext as SuperTokensUserContextWithCache)._default };
  delete defaults.coreCallCache;
  delete defaults.core_call_cache;
  Object.defineProperty(context, "_default", { configurable: true, enumerable: true, writable: true, value: defaults });
  return context;
}

export function resolveTenantId(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  return req.getKeyValueFromQuery("tenantId") || PUBLIC_TENANT_ID;
}

export function rewriteLinkPath(
  inputUrl: string,
  targetPath: string,
  searchParams?: Record<string, string>,
  compactMagicLinks?: boolean,
) {
  const pathname = `/${targetPath.replace(/^\//, "")}`;
  let url: URL;
  try {
    url = new URL(inputUrl);
  } catch {
    const hashIndex = compactMagicLinks ? inputUrl.indexOf("#") : -1;
    const hash = hashIndex === -1 ? "" : inputUrl.slice(hashIndex);
    const relativeUrl = hashIndex === -1 ? inputUrl : inputUrl.slice(0, hashIndex);
    const [path = inputUrl, ...queryParts] = relativeUrl
      .replace(/(\/?)auth\/verify[^?]*/, (_, slash: string) =>
        compactMagicLinks ? pathname : `${slash}${targetPath}`,
      )
      .split("?");
    const query = compactMagicLinks ? queryParts.join("?") : queryParts[0];
    const params = new URLSearchParams(query);
    for (const [key, value] of Object.entries(searchParams ?? {})) {
      params.set(key, value);
    }
    if (compactMagicLinks) compactMagicLinkParams(params);
    const queryString = params.toString();
    return `${path}${queryString ? `?${queryString}` : ""}${hash}`;
  }
  url.pathname = pathname;
  for (const [key, value] of Object.entries(searchParams ?? {})) {
    url.searchParams.set(key, value);
  }
  if (compactMagicLinks) compactMagicLinkParams(url.searchParams);
  return url.toString();
}

export function rewriteLinkToBaseUrl(
  inputUrl: string,
  targetPath: string,
  baseUrl: string,
  searchParams?: Record<string, string>,
  compactMagicLinks?: boolean,
) {
  const normalizedBaseUrl = baseUrl.endsWith("://")
    ? baseUrl
    : baseUrl.replace(/\/+$/, "") + "/";
  const targetUrl = new URL(
    `${normalizedBaseUrl}${targetPath.replace(/^\//, "")}`,
  );

  try {
    const sourceUrl = new URL(inputUrl);
    targetUrl.search = sourceUrl.search;
    targetUrl.hash = sourceUrl.hash;
  } catch {
    const [, query = ""] = inputUrl.split("?");
    targetUrl.search = query ? `?${query.split("#")[0]}` : "";
    const hash = inputUrl.split("#")[1];
    targetUrl.hash = hash ? `#${hash}` : "";
  }

  for (const [key, value] of Object.entries(searchParams ?? {})) {
    targetUrl.searchParams.set(key, value);
  }
  if (compactMagicLinks) compactMagicLinkParams(targetUrl.searchParams);

  return targetUrl.toString();
}

export async function parseRequest(req: SuperTokensRequest): Promise<{
  token: string;
}> {
  const authHeader = req.getHeaderValue("authorization");
  if (!authHeader) {
    throw new RowndPluginError("MISSING_AUTHORIZATION_HEADER");
  }

  const token = authHeader.replace(/^Bearer /i, "");
  if (!token) {
    throw new RowndPluginError("INVALID_TOKEN");
  }

  return {
    token,
  };
}

export async function getJsonBody(req: SuperTokensRequest): Promise<unknown> {
  return req.getJSONBody();
}

export function parseGuestBody(value: unknown) {
  if (!isJsonRecord(value)) {
    return {};
  }

  return {
    authLevel:
      typeof value.auth_level === "string" ? value.auth_level : undefined,
  };
}

export function parseUpdateUserBody(value: unknown): {
  data?: JsonRecord;
  context?: JsonRecord;
} {
  if (!isJsonRecord(value) || !isJsonRecord(value.data)) {
    return {};
  }

  return {
    data: value.data,
    ...(isJsonRecord(value.context) ? { context: value.context } : {}),
  };
}

export function parseUpdateMetaBody(value: unknown): { meta?: JsonRecord } {
  if (!isJsonRecord(value) || !isJsonRecord(value.meta)) {
    return {};
  }

  return { meta: value.meta };
}

export function parseUpdateFieldBody(value: unknown): {
  value?: JsonValue;
  context?: JsonRecord;
} {
  if (!isJsonRecord(value) || !hasOwn(value, "value")) {
    return {};
  }

  return {
    value: value.value as JsonValue,
    ...(isJsonRecord(value.context) ? { context: value.context } : {}),
  };
}

export function missingFieldResponse() {
  return {
    status: "ERROR" as const,
    code: 400,
    message: "field is required",
  };
}

export function isJsonRecord(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function hasOwn<T extends object, K extends PropertyKey>(
  value: T,
  key: K,
): value is T & Record<K, unknown> {
  return Object.prototype.hasOwnProperty.call(value, key);
}

export function getStringList(value: unknown) {
  if (Array.isArray(value)) {
    return value.filter((entry): entry is string => typeof entry === "string");
  }

  return typeof value === "string" ? [value] : [];
}

export function getErrorMessage(error: unknown) {
  return error instanceof Error ? error.message : "Unknown error";
}

export function getAppInfoString(value: {
  getAsStringDangerous: () => string;
}) {
  return value.getAsStringDangerous();
}

export function getWebsiteDomain(input: {
  stConfig: SuperTokensPublicConfig;
  request?: any;
  userContext?: Record<string, any>;
}) {
  return getAppInfoString(
    input.stConfig.appInfo.getOrigin({
      request: input.request,
      userContext: (input.userContext ?? {}) as any,
    }),
  );
}

export function normalizeClientDomain(value: string) {
  if (value.endsWith("://")) {
    return value;
  }

  const parsed = new URL(value);
  if (parsed.protocol === "http:" || parsed.protocol === "https:") {
    return parsed.origin;
  }

  return `${parsed.protocol}//${parsed.host}`;
}

function resolveClientDomain(input: {
  clientDomain?: string;
  pluginConfig: RowndPluginNormalisedConfig;
  websiteDomain: string;
}) {
  if (!input.clientDomain) {
    return input.websiteDomain;
  }

  const resolved = input.pluginConfig.clientDomains?.[input.clientDomain];
  if (!resolved) {
    throw new Error(`Unknown clientDomain key: ${input.clientDomain}`);
  }

  return resolved;
}

export function resolveAllowedClientDomain(input: {
  clientDomain?: string;
  pluginConfig: RowndPluginNormalisedConfig;
  stConfig: SuperTokensPublicConfig;
  request?: any;
  userContext?: Record<string, any>;
}) {
  const websiteDomain = getWebsiteDomain(input);
  const resolvedClientDomain = resolveClientDomain({
    clientDomain: input.clientDomain,
    pluginConfig: input.pluginConfig,
    websiteDomain,
  });
  const normalizedClientDomain = normalizeClientDomain(resolvedClientDomain);
  const allowed = [
    websiteDomain,
    ...Object.values(input.pluginConfig.clientDomains ?? {}),
  ].map(normalizeClientDomain);

  if (!allowed.includes(normalizedClientDomain)) {
    throw new Error(`clientDomain is not allowed: ${resolvedClientDomain}`);
  }

  return normalizedClientDomain;
}

export function normalizeRedirectToPathForClientDomain(
  redirectToPath: string | undefined,
  clientDomain: string,
) {
  if (!redirectToPath) {
    return undefined;
  }

  if (redirectToPath === "NATIVE_APP") {
    return redirectToPath;
  }

  if (redirectToPath.startsWith("//")) {
    throw new Error("redirectToPath cannot be schemaless");
  }

  const normalizedClientDomain = normalizeClientDomain(clientDomain);
  const redirectUrl = new URL(
    redirectToPath,
    normalizedClientDomain.endsWith("://")
      ? "http://localhost"
      : normalizedClientDomain,
  );
  const hasExplicitScheme = /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(redirectToPath);

  if (hasExplicitScheme) {
    if (redirectUrl.protocol !== "http:" && redirectUrl.protocol !== "https:") {
      throw new Error("redirectToPath must be http(s) or relative");
    }

    if (redirectUrl.origin !== normalizedClientDomain) {
      throw new Error("redirectToPath must match clientDomain");
    }
  }

  return `${redirectUrl.pathname}${redirectUrl.search}${redirectUrl.hash}`;
}

export function assertAllowedBypassRedirectPath(
  pluginConfig: RowndPluginNormalisedConfig,
  redirectToPath: string | undefined,
) {
  if (!redirectToPath) {
    throw new Error(
      "redirectToPath is required for confirmation bypass magic links",
    );
  }

  const allowedRedirectPaths =
    pluginConfig.crossDeviceConfirmationBypass?.allowedRedirectPaths ?? [];
  if (allowedRedirectPaths.length === 0) {
    throw new Error(
      "crossDeviceConfirmationBypass.allowedRedirectPaths must be configured",
    );
  }

  if (!allowedRedirectPaths.includes(redirectToPath)) {
    throw new Error(
      `redirectToPath is not allowed for confirmation bypass: ${redirectToPath}`,
    );
  }
}

export function getMagicLinkBootstrapParams(input: {
  appKey: string;
  apiDomain: string;
  apiBasePath: string;
  appVariantId?: string;
  displayContext?: "browser" | "mobile_app" | "customer_web_view";
  redirectToPath?: string;
  clientDomainKey?: string;
  oauthLoginChallenge?: string;
}) {
  return {
    appKey: input.appKey,
    apiDomain: input.apiDomain,
    apiBasePath: input.apiBasePath,
    ...(input.appVariantId ? { appVariantId: input.appVariantId } : {}),
    ...(input.displayContext ? { displayContext: input.displayContext } : {}),
    ...(input.redirectToPath ? { redirectToPath: input.redirectToPath } : {}),
    ...(input.clientDomainKey ? { clientDomain: input.clientDomainKey } : {}),
    ...(input.oauthLoginChallenge
      ? { oauthLoginChallenge: input.oauthLoginChallenge }
      : {}),
  };
}

function supportsShortMagicLinkPath(clientDomain: string) {
  const { protocol, hostname } = new URL(clientDomain);
  if (protocol !== "https:" && protocol !== "http:") {
    return !["file:", "ftp:", "ws:", "wss:"].includes(protocol);
  }
  return ["rownd-hub.supertokens.com", "rownd-hub.supertokens.io"].some(
    (hubHost) => hostname === hubHost || hostname.endsWith(`.${hubHost}`),
  );
}

export function rewriteMagicLink(input: {
  magicLink: string;
  base?: { url: string; source: "client-domain" | "website-domain" };
  bootstrapParams: Record<string, string>;
  compaction: MagicLinkCompaction;
}) {
  const targetPath =
    input.compaction === "capability" &&
    input.base?.source === "client-domain" &&
    supportsShortMagicLinkPath(input.base.url)
      ? HUB_SHORT_LOGIN_PAGE_PATH
      : HUB_LOGIN_PAGE_PATH;
  const compact = input.compaction !== "none";
  if (!input.base) {
    return rewriteLinkPath(input.magicLink, targetPath, input.bootstrapParams, compact);
  }
  return rewriteLinkToBaseUrl(
    input.magicLink,
    targetPath,
    input.base.url,
    input.bootstrapParams,
    compact,
  );
}

export function getRequestedAppVariantIdFromRequest(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  return req.getKeyValueFromQuery("app_variant_id");
}

export function getRequestedDisplayContextFromRequest(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  const displayContext = req.getKeyValueFromQuery("rownd_display_context");
  return displayContext === "browser" ||
    displayContext === "mobile_app" ||
    displayContext === "customer_web_view"
    ? displayContext
    : undefined;
}

export function getRequestedLinkCapabilitiesFromRequest(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  return parseLinkCapabilities(
    req.getKeyValueFromQuery("rownd_link_capabilities"),
  );
}

export function getRequestedClientDomainFromRequest(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  const clientDomain = req.getKeyValueFromQuery("rownd_client_domain");
  return typeof clientDomain === "string" && clientDomain.length > 0
    ? clientDomain
    : undefined;
}

export function getRequestedRedirectToPathFromRequest(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  const redirectToPath = req.getKeyValueFromQuery("rownd_redirect_to_path");
  return typeof redirectToPath === "string" && redirectToPath.length > 0
    ? redirectToPath
    : undefined;
}

export function getRequestedOAuthLoginChallengeFromRequest(
  req: Pick<SuperTokensRequest, "getKeyValueFromQuery">,
) {
  const loginChallenge = req.getKeyValueFromQuery(
    ROWND_OAUTH_LOGIN_CHALLENGE_PARAM,
  );
  return typeof loginChallenge === "string" && loginChallenge.length > 0
    ? loginChallenge
    : undefined;
}
