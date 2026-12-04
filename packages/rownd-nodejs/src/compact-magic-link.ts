import {
  PASSWORDLESS_BYPASS_DEVICE_CONFIRMATION_PARAM,
  PUBLIC_TENANT_ID,
} from "./constants";
import type { RowndLinkCapability } from "./types";

const aliases: Record<string, [string, Record<string, string>?]> = {
  appVariantId: ["v"],
  displayContext: ["d", { mobile_app: "m", customer_web_view: "w" }],
  clientDomain: ["c"],
  redirectToPath: ["r"],
  oauthLoginChallenge: ["o"],
  rowndAuthIntent: ["i", { sign_up: "u" }],
  rowndReauthenticate: ["ra", { true: "1" }],
  [PASSWORDLESS_BYPASS_DEVICE_CONFIRMATION_PARAM]: ["bd", { true: "1" }],
};

const knownLinkCapabilities: readonly RowndLinkCapability[] = ["compact"];

export type MagicLinkCompaction = "none" | "web" | "capability";

/**
 * Accepts the Hub's comma-separated `rownd_link_capabilities` query value or a
 * userContext/API array. Unknown values are dropped so newer clients can
 * advertise capabilities this plugin version does not understand.
 */
export function parseLinkCapabilities(
  value: unknown,
): RowndLinkCapability[] | undefined {
  const values =
    typeof value === "string"
      ? value.split(",")
      : Array.isArray(value)
        ? value.filter((entry): entry is string => typeof entry === "string")
        : [];
  const capabilities = knownLinkCapabilities.filter((capability) =>
    values.some((entry) => entry.trim() === capability),
  );
  return capabilities.length > 0 ? capabilities : undefined;
}

/**
 * Native SDKs rebuild incoming links on their own Hub base URL, so a compact
 * link only works in-app when the SDK says it can restore the omitted
 * bootstrap config. Older builds get the full link.
 */
export function getMagicLinkCompaction(input: {
  compactMagicLinks?: boolean;
  displayContext?: unknown;
  clientDomainKey?: string;
  linkCapabilities?: unknown;
}): MagicLinkCompaction {
  if (!input.compactMagicLinks) return "none";
  if (input.displayContext !== "mobile_app" && input.clientDomainKey !== "mobile") {
    return "web";
  }
  return parseLinkCapabilities(input.linkCapabilities)?.includes("compact")
    ? "capability"
    : "none";
}

export function compactMagicLinkParams(params: URLSearchParams) {
  params.delete("appKey");
  params.delete("apiDomain");
  params.delete("apiBasePath");
  params.delete("passwordlessFlowType");
  params.delete("f");
  if (params.get("tenantId") === PUBLIC_TENANT_ID) {
    params.delete("tenantId");
  }

  for (const [name, [alias, values]] of Object.entries(aliases)) {
    const value = params.get(name);
    if (value === null) continue;
    params.delete(name);
    if (!values) {
      params.set(alias, value);
    } else if (Object.prototype.hasOwnProperty.call(values, value)) {
      params.set(alias, values[value]!);
    } else {
      params.delete(alias);
    }
  }
  if (params.get("i") !== "u") {
    params.delete("i");
  }
}
