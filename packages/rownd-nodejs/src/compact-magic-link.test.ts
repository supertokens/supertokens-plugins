import Passwordless from "supertokens-node/recipe/passwordless";
import { afterEach, describe, expect, it, vi } from "vitest";

import { compactMagicLinkParams } from "./compact-magic-link";
import { getPluginConfig, resolvePluginConfigSnapshot } from "./config";
import { RowndConfigResolutionError } from "./errors";
import { init } from "./plugin";
import {
  createMagicLinkWithConfirmationBypass,
  type CreateMagicLinkWithConfirmationBypassInput,
} from "./supertokens-repository";
import type { RowndPluginConfig } from "./types";

const website = "https://hub.example.com";
const mobile = "https://mobile.example.com";
const hub = "https://stardust.rownd-hub.supertokens.com";
const clientDomains = { mobile };

function makePlugin(config: Partial<RowndPluginConfig>, websiteDomain = website) {
  const plugin = init({
    rowndAppKey: "test-key",
    rowndAppSecret: "test-secret",
    disableRowndUserMigration: true,
    ...config,
  }) as any;
  plugin.routeHandlers({
    appInfo: {
      apiDomain: { getAsStringDangerous: () => "https://api.example.com" },
      apiBasePath: { getAsStringDangerous: () => "/auth" },
      websiteBasePath: { getAsStringDangerous: () => "/auth" },
      getOrigin: () => ({ getAsStringDangerous: () => websiteDomain }),
    },
  });
  return plugin;
}

describe("compact magic links", () => {
  afterEach(() => vi.restoreAllMocks());

  it.each([undefined, false])("preserves legacy email and SMS URLs with the flag set to %s", async (compactMagicLinks) => {
    const plugin = makePlugin({ clientDomains, compactMagicLinks });
    const config = plugin.overrideMap.passwordless.config({});
    const sendEmail = vi.fn();
    const sendSms = vi.fn();
    const input = {
      urlWithLinkCode: `${website}/auth/verify?preAuthSessionId=pid&tenantId=public#code`,
      userInputCode: "123456",
      userContext: {
        rowndAppVariantId: "variant",
        rowndDisplayContext: "mobile_app",
        rowndClientDomain: "mobile",
        rowndRedirectToPath: "/profile",
        rowndOAuthLoginChallenge: "challenge",
        rowndAuthIntent: "sign_in",
        rowndReauthenticate: true,
      },
    };
    await config.emailDelivery.override({ sendEmail }).sendEmail(input);
    await config.smsDelivery.override({ sendSms }).sendSms(input);

    const legacy = `${mobile}/account/login?preAuthSessionId=pid&tenantId=public&appKey=test-key&apiDomain=https%3A%2F%2Fapi.example.com&apiBasePath=%2Fauth&passwordlessFlowType=USER_INPUT_CODE_AND_MAGIC_LINK&appVariantId=variant&displayContext=mobile_app&redirectToPath=%2Fprofile&oauthLoginChallenge=challenge&rowndAuthIntent=sign_in&rowndReauthenticate=true#code`;
    expect(sendEmail).toHaveBeenCalledWith({ ...input, urlWithLinkCode: legacy });
    expect(sendSms).toHaveBeenCalledWith({ ...input, urlWithLinkCode: legacy });
  });

  it("compacts email magic links using tenant-resolved configuration", async () => {
    const plugin = makePlugin({
      resolveConfig: async ({ tenantId }) => ({ clientDomains, compactMagicLinks: tenantId === "public" }),
    });
    const sendEmail = vi.fn();
    const delivery = plugin.overrideMap.passwordless.config({}).emailDelivery.override({ sendEmail });
    const { userContext } = await resolvePluginConfigSnapshot(getPluginConfig()!, {
      tenantId: "public",
      userContext: {
        rowndAppVariantId: "variant",
        rowndDisplayContext: "customer_web_view",
        rowndClientDomain: "mobile",
        rowndRedirectToPath: "/profile?tab=security",
        rowndOAuthLoginChallenge: "challenge",
        rowndAuthIntent: "sign_up",
        rowndReauthenticate: true,
        rowndLinkCapabilities: ["compact"],
      },
    });
    const input = {
      urlWithLinkCode: `${website}/auth/verify?preAuthSessionId=pid&tenantId=public#code`,
      userInputCode: "123456",
      userContext,
    };
    await delivery.sendEmail(input);

    expect(sendEmail).toHaveBeenCalledWith({
      ...input,
      urlWithLinkCode: `${mobile}/account/login?preAuthSessionId=pid&v=variant&d=w&r=%2Fprofile%3Ftab%3Dsecurity&o=challenge&i=u&ra=1#code`,
    });
  });

  it.each(["", "/prefix"])("compacts relative SMS magic links with path prefix %j, keeping a non-public tenant and hash", async (prefix) => {
    const plugin = makePlugin({ compactMagicLinks: true });
    const sendSms = vi.fn();
    const delivery = plugin.overrideMap.passwordless.config({}).smsDelivery.override({ sendSms });
    const input = {
      urlWithLinkCode: `${prefix}/auth/verify?preAuthSessionId=pid&tenantId=customer&displayContext=browser#code%2B?tail`,
      userContext: { rowndDisplayContext: "mobile_app", rowndAuthIntent: "sign_in", rowndLinkCapabilities: ["compact"] },
    };
    await delivery.sendSms(input);

    expect(sendSms).toHaveBeenCalledWith({
      ...input,
      urlWithLinkCode: `${prefix}/account/login?preAuthSessionId=pid&tenantId=customer&d=m&i=i#code%2B?tail`,
    });
  });

  it.each([
    [false, `${mobile}/account/login?preAuthSessionId=pid&tenantId=public&appKey=test-key&apiDomain=https%3A%2F%2Fapi.example.com&apiBasePath=%2Fauth&displayContext=browser&redirectToPath=%2Fprofile&clientDomain=mobile&oauthLoginChallenge=challenge&bypassDeviceConfirmation=true#code`],
    [true, `${mobile}/account/login?preAuthSessionId=pid&c=mobile&r=%2Fprofile&o=challenge&bd=1#code`],
  ])("rewrites confirmation-bypass links with the resolved flag set to %s", async (compactMagicLinks, expected) => {
    makePlugin({
      compactMagicLinks: !compactMagicLinks,
      resolveConfig: async () => ({
        clientDomains,
        compactMagicLinks,
        crossDeviceConfirmationBypass: { allowedRedirectPaths: ["/profile"] },
      }),
    });
    vi.spyOn(Passwordless, "createCode").mockResolvedValue({
      status: "OK",
      preAuthSessionId: "pid",
      linkCode: "code",
      deviceId: "device",
      userInputCode: "123456",
      codeLifetime: 1000,
      codeId: "code-id",
    });
    const link = await createMagicLinkWithConfirmationBypass({
      phoneNumber: "+12025550123",
      clientDomain: "mobile",
      displayContext: "browser",
      redirectToPath: "/profile",
      userContext: { rowndOAuthLoginChallenge: "challenge" },
      linkCapabilities: ["compact"],
    });

    expect(link).toBe(expected);
  });

  it("leaves email verification links unchanged with compact magic links enabled", async () => {
    const plugin = makePlugin({ clientDomains, compactMagicLinks: true });
    const sendEmail = vi.fn();
    const delivery = plugin.overrideMap.emailverification.config({}).emailDelivery.override({ sendEmail });
    const input = {
      emailVerifyLink: `${website}/auth/verify-email?token=token&tenantId=public`,
      userContext: { rowndDisplayContext: "mobile_app", rowndLinkCapabilities: ["compact"] },
    };
    await delivery.sendEmail(input);

    expect(sendEmail).toHaveBeenCalledWith({
      ...input,
      emailVerifyLink: `${mobile}/account/verify-email?token=token&tenantId=public&appKey=test-key&apiDomain=https%3A%2F%2Fapi.example.com&apiBasePath=%2Fauth&displayContext=mobile_app`,
    });
  });

  it.each([
    ["passwordlessFlowType=USER_INPUT_CODE&f=c", ""],
    ["passwordlessFlowType=MAGIC_LINK&f=l", ""],
    ["passwordlessFlowType=USER_INPUT_CODE_AND_MAGIC_LINK&f=cl", ""],
    ["f=cl", ""],
    ["rowndAuthIntent=sign_up&i=i", "i=u"],
    ["i=u", "i=u"],
    ["rowndAuthIntent=sign_in&i=u", "i=i"],
    ["i=i", "i=i"],
    ["d=m&displayContext=browser", ""],
    ["ra=1&rowndReauthenticate=false", ""],
    ["bd=1&bypassDeviceConfirmation=false", ""],
    ["preAuthSessionId=pid&d=m&displayContext=browser&ra=1&rowndReauthenticate=false&bd=1&bypassDeviceConfirmation=false", "preAuthSessionId=pid"],
  ])("encodes intent and drops unused parameters and aliases (%s)", (query, expected) => {
    const params = new URLSearchParams(query);
    compactMagicLinkParams(params);
    expect(params.toString()).toBe(expected);
  });

  it("rejects non-boolean compactMagicLinks in init() and resolveConfig()", async () => {
    expect(() =>
      init({
        rowndAppKey: "test-key",
        rowndAppSecret: "test-secret",
        disableRowndUserMigration: true,
        compactMagicLinks: "true" as unknown as boolean,
      }),
    ).toThrow("compactMagicLinks must be a boolean in plugin config");

    makePlugin({
      resolveConfig: async () => ({
        compactMagicLinks: "true" as unknown as boolean,
      }),
    });
    await expect(
      resolvePluginConfigSnapshot(getPluginConfig()!, {
        tenantId: "public",
        userContext: {},
      }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof RowndConfigResolutionError &&
        err.cause instanceof Error &&
        err.cause.message === "compactMagicLinks must be a boolean in plugin config",
    );
  });

  it("compacts magic links with custom mobile deep-link scheme", async () => {
    const plugin = makePlugin({
      clientDomains: { mobile: "myapp://" },
      compactMagicLinks: true,
    });
    const sendEmail = vi.fn();
    const delivery = plugin.overrideMap.passwordless.config({}).emailDelivery.override({ sendEmail });
    const input = {
      urlWithLinkCode: `${website}/auth/verify?preAuthSessionId=pid&tenantId=public#code`,
      userInputCode: "123456",
      userContext: {
        rowndClientDomain: "mobile",
        rowndDisplayContext: "mobile_app",
        rowndRedirectToPath: "/home",
        rowndLinkCapabilities: ["compact"],
      },
    };
    await delivery.sendEmail(input);

    expect(sendEmail).toHaveBeenCalledWith({
      ...input,
      urlWithLinkCode: "myapp://l?preAuthSessionId=pid&d=m&r=%2Fhome#code",
    });
  });

  it.each([
    ["mobile_app", "d=m"],
    ["customer_web_view", "d=w"],
  ] as const)(
    "compacts confirmation-bypass links with displayContext=%s",
    async (displayContext, expectedDisplayParam) => {
      makePlugin({
        clientDomains,
        compactMagicLinks: true,
        crossDeviceConfirmationBypass: { allowedRedirectPaths: ["/profile"] },
      });
      vi.spyOn(Passwordless, "createCode").mockResolvedValue({
        status: "OK",
        preAuthSessionId: "pid",
        linkCode: "code",
        deviceId: "device",
        userInputCode: "123456",
        codeLifetime: 1000,
        codeId: "code-id",
      });
      const link = await createMagicLinkWithConfirmationBypass({
        phoneNumber: "+12025550123",
        clientDomain: "mobile",
        displayContext,
        redirectToPath: "/profile",
        linkCapabilities: ["compact"],
      });

      expect(link).toBe(
        `${mobile}/account/login?preAuthSessionId=pid&${expectedDisplayParam}&c=mobile&r=%2Fprofile&bd=1#code`,
      );
    },
  );
});

describe("compact magic link capabilities", () => {
  afterEach(() => vi.restoreAllMocks());

  const linkContext = {
    rowndAppVariantId: "variant",
    rowndClientDomain: "mobile",
    rowndRedirectToPath: "/profile",
    rowndOAuthLoginChallenge: "challenge",
    rowndAuthIntent: "sign_in",
    rowndReauthenticate: true,
  };
  const fullMobileLink = `${mobile}/account/login?preAuthSessionId=pid&tenantId=public&appKey=test-key&apiDomain=https%3A%2F%2Fapi.example.com&apiBasePath=%2Fauth&passwordlessFlowType=USER_INPUT_CODE_AND_MAGIC_LINK&appVariantId=variant&displayContext=mobile_app&redirectToPath=%2Fprofile&oauthLoginChallenge=challenge&rowndAuthIntent=sign_in&rowndReauthenticate=true#code`;
  const compactLink = (displayParam: string) =>
    `${mobile}/account/login?preAuthSessionId=pid&v=variant${displayParam}&r=%2Fprofile&o=challenge&i=i&ra=1#code`;

  async function deliver(
    plugin: any,
    userContext: Record<string, unknown>,
    urlWithLinkCode = `${website}/auth/verify?preAuthSessionId=pid&tenantId=public#code`,
  ) {
    const config = plugin.overrideMap.passwordless.config({});
    const sendEmail = vi.fn();
    const sendSms = vi.fn();
    const input = {
      urlWithLinkCode,
      userInputCode: "123456",
      userContext,
    };
    await config.emailDelivery.override({ sendEmail }).sendEmail(input);
    await config.smsDelivery.override({ sendSms }).sendSms(input);
    return [sendEmail.mock.calls[0]![0].urlWithLinkCode, sendSms.mock.calls[0]![0].urlWithLinkCode];
  }

  it.each([
    ["https://rownd-hub.supertokens.com", "/l"],
    [hub, "/l"],
    ["https://rownd-hub.supertokens.io", "/l"],
    ["https://preview.rownd-hub.supertokens.io", "/l"],
    ["https://rownd-hub.supertokens.com.evil.example", "/account/login"],
    ["https://evilrownd-hub.supertokens.com", "/account/login"],
    ["https://login.customer.example", "/account/login"],
  ])("selects the compact path for capability-gated links to %s", async (base, path) => {
    const plugin = makePlugin({ clientDomains: { mobile: base }, compactMagicLinks: true });
    const links = await deliver(plugin, {
      rowndClientDomain: "mobile",
      rowndDisplayContext: "browser",
      rowndLinkCapabilities: ["compact"],
    }, `${website}/auth/verify?preAuthSessionId=pid%2B%2F%3D&tenantId=public#code%2B?tail`);
    const expected = `${base}${path}?preAuthSessionId=pid%2B%2F%3D#code%2B?tail`;

    expect(links).toEqual([expected, expected]);
  });

  it.each(["browser", "customer_web_view"])("keeps the long path for ungated %s links on Hub hosts", async (rowndDisplayContext) => {
    const plugin = makePlugin({ clientDomains: { browser: hub }, compactMagicLinks: true });
    const links = await deliver(plugin, {
      rowndDisplayContext,
      rowndLinkCapabilities: ["compact"],
    });
    const display = rowndDisplayContext === "customer_web_view" ? "&d=w" : "";
    const expected = `${hub}/account/login?preAuthSessionId=pid${display}#code`;

    expect(links).toEqual([expected, expected]);
  });

  it("keeps the long path when the Hub host is the website-domain fallback", async () => {
    const plugin = makePlugin({ compactMagicLinks: true }, hub);
    const links = await deliver(plugin, {
      rowndDisplayContext: "mobile_app",
      rowndLinkCapabilities: ["compact"],
    }, `${hub}/auth/verify?preAuthSessionId=pid&tenantId=public#code`);
    const expected = `${hub}/account/login?preAuthSessionId=pid&d=m#code`;

    expect(links).toEqual([expected, expected]);
  });

  it.each([
    ["absent", undefined],
    ["empty", []],
    ["unknown", ["full", "Compact", "compact-v2"]],
    ["non-string", [1, null, { compact: true }]],
    ["object", { compact: true }],
  ])("sends mobile_app the same full link as compactMagicLinks=false when capabilities are %s", async (_, rowndLinkCapabilities) => {
    const userContext = { ...linkContext, rowndDisplayContext: "mobile_app", rowndLinkCapabilities };
    const disabled = await deliver(makePlugin({ clientDomains, compactMagicLinks: false }), userContext);
    const enabled = await deliver(makePlugin({ clientDomains, compactMagicLinks: true }), userContext);

    expect(disabled).toEqual([fullMobileLink, fullMobileLink]);
    expect(enabled).toEqual(disabled);
  });

  it.each([
    [["compact"]],
    [["full", " compact ", "compact"]],
  ])("compacts mobile_app links when capabilities %j include compact", async (rowndLinkCapabilities) => {
    const links = await deliver(makePlugin({ clientDomains, compactMagicLinks: true }), {
      ...linkContext,
      rowndDisplayContext: "mobile_app",
      rowndLinkCapabilities,
    });

    expect(links).toEqual([compactLink("&d=m"), compactLink("&d=m")]);
  });

  it("never compacts mobile_app links with the capability when compactMagicLinks is off", async () => {
    const links = await deliver(makePlugin({ clientDomains, compactMagicLinks: false }), {
      ...linkContext,
      rowndDisplayContext: "mobile_app",
      rowndLinkCapabilities: ["compact"],
    });

    expect(links).toEqual([fullMobileLink, fullMobileLink]);
  });

  it.each([
    ["browser", ""],
    ["customer_web_view", "&d=w"],
    [undefined, ""],
  ])("compacts %s links to a non-mobile client domain without a capability", async (rowndDisplayContext, displayParam) => {
    const links = await deliver(makePlugin({
      clientDomains: { web: mobile },
      compactMagicLinks: true,
    }), {
      ...linkContext,
      rowndClientDomain: "web",
      rowndDisplayContext,
    });

    expect(links).toEqual([compactLink(displayParam), compactLink(displayParam)]);
  });

  async function callApi(
    plugin: ReturnType<typeof makePlugin>,
    api: "createCodePOST" | "resendCodePOST",
    query: Record<string, string>,
    userContext: Record<string, unknown> = {},
  ) {
    const original = vi.fn().mockResolvedValue({ status: "OK" });
    const device = {
      preAuthSessionId: "pid",
      failedCodeInputAttemptCount: 0,
      phoneNumber: "+12025550123",
      codes: [],
    };
    await plugin.overrideMap.passwordless.apis({ [api]: original })[api]({
      phoneNumber: "+12025550123",
      deviceId: "device",
      preAuthSessionId: "pid",
      options: {
        req: {
          getKeyValueFromQuery: (key: string) => query[key],
          getJSONBody: async () => ({}),
        },
        recipeImplementation: {
          listCodesByDeviceId: vi.fn().mockResolvedValue(device),
          listCodesByPreAuthSessionId: vi.fn().mockResolvedValue(device),
        },
      },
      userContext,
    });
    expect(original).toHaveBeenCalledTimes(1);
    return original.mock.calls[0]![0].userContext;
  }

  const fullRequestLink = `${mobile}/account/login?preAuthSessionId=pid&tenantId=public&appKey=test-key&apiDomain=https%3A%2F%2Fapi.example.com&apiBasePath=%2Fauth`;
  const compactRequestLink = `${mobile}/account/login?preAuthSessionId=pid`;

  describe.each(["createCodePOST", "resendCodePOST"] as const)("%s", (api) => {
    it.each([
      ["compact", ["compact"]],
      ["unknown, compact ,compact", ["compact"]],
      ["COMPACT,full", undefined],
      ["", undefined],
    ])("reads rownd_link_capabilities=%j as %j", async (capabilities, expected) => {
      const plugin = makePlugin({ clientDomains, compactMagicLinks: true });
      const userContext = await callApi(plugin, api, { rownd_link_capabilities: capabilities });
      expect(userContext.rowndLinkCapabilities).toEqual(expected);
    });

    it("ignores a caller-supplied capability when the request has none", async () => {
      const plugin = makePlugin({ clientDomains, compactMagicLinks: true });
      const userContext = await callApi(plugin, api, {}, { rowndLinkCapabilities: ["compact"] });
      expect(userContext.rowndLinkCapabilities).toBeUndefined();
    });

    it.each([
      [{ rownd_link_capabilities: "compact" }, `${compactRequestLink}&d=m#code`],
      [{}, `${fullRequestLink}&passwordlessFlowType=USER_INPUT_CODE_AND_MAGIC_LINK&displayContext=mobile_app#code`],
    ])("emits the mobile_app link for request query %j", async (query, expected) => {
      const plugin = makePlugin({ clientDomains, compactMagicLinks: true });
      const userContext = await callApi(plugin, api, { rownd_display_context: "mobile_app", ...query });
      expect(await deliver(plugin, userContext)).toEqual([expected, expected]);
    });

    it.each([undefined, "invalid", "browser"])("requires the capability for the mobile domain with display context %s", async (displayContext) => {
      const query = {
        rownd_client_domain: "mobile",
        ...(displayContext === undefined ? {} : { rownd_display_context: displayContext }),
      };
      const disabled = makePlugin({ clientDomains, compactMagicLinks: false });
      const full = await deliver(disabled, await callApi(disabled, api, query));
      const displayParam = displayContext === "browser" ? "&displayContext=browser" : "";
      const expected = `${fullRequestLink}&passwordlessFlowType=USER_INPUT_CODE_AND_MAGIC_LINK${displayParam}#code`;
      expect(full).toEqual([expected, expected]);

      const enabled = makePlugin({ clientDomains, compactMagicLinks: true });
      expect(await deliver(enabled, await callApi(enabled, api, query))).toEqual(full);

      const capableContext = await callApi(enabled, api, { ...query, rownd_link_capabilities: "compact" });
      const compact = `${compactRequestLink}#code`;
      expect(await deliver(enabled, capableContext)).toEqual([compact, compact]);
    });
  });

  it.each([true, false])("negotiates create and resend independently (create advertises compact: %s)", async (createSupportsCompact) => {
    const plugin = makePlugin({ clientDomains, compactMagicLinks: true });
    const mobileQuery = { rownd_client_domain: "mobile" };
    const capableQuery = { ...mobileQuery, rownd_link_capabilities: "compact" };
    const createContext = await callApi(plugin, "createCodePOST", createSupportsCompact ? capableQuery : mobileQuery);
    const resendContext = await callApi(plugin, "resendCodePOST", createSupportsCompact ? mobileQuery : capableQuery);
    const full = `${fullRequestLink}&passwordlessFlowType=USER_INPUT_CODE_AND_MAGIC_LINK#code`;
    const compact = `${compactRequestLink}#code`;

    expect(await deliver(plugin, createContext)).toEqual(createSupportsCompact ? [compact, compact] : [full, full]);
    expect(await deliver(plugin, resendContext)).toEqual(createSupportsCompact ? [full, full] : [compact, compact]);
  });

  describe("createMagicLinkWithConfirmationBypass", () => {
    const fullBypassLink = `${mobile}/account/login?preAuthSessionId=pid&tenantId=public&appKey=test-key&apiDomain=https%3A%2F%2Fapi.example.com&apiBasePath=%2Fauth&displayContext=mobile_app&redirectToPath=%2Fprofile&clientDomain=mobile&bypassDeviceConfirmation=true#code`;

    async function createBypassLink(
      compactMagicLinks: boolean,
      options: Pick<CreateMagicLinkWithConfirmationBypassInput, "clientDomain" | "displayContext" | "linkCapabilities">,
      mobileBase = mobile,
      websiteDomain = website,
    ) {
      makePlugin({
        clientDomains: { mobile: mobileBase, web: mobile },
        compactMagicLinks,
        crossDeviceConfirmationBypass: { allowedRedirectPaths: ["/profile"] },
      }, websiteDomain);
      const createCode = vi.spyOn(Passwordless, "createCode").mockResolvedValue({
        status: "OK",
        preAuthSessionId: "pid",
        linkCode: "code",
        deviceId: "device",
        userInputCode: "123456",
        codeLifetime: 1000,
        codeId: "code-id",
      });
      const link = await createMagicLinkWithConfirmationBypass({
        phoneNumber: "+12025550123",
        redirectToPath: "/profile",
        ...options,
      });
      return { link, userContext: createCode.mock.lastCall![0].userContext };
    }

    it.each([
      ["absent", undefined],
      ["empty", []],
      ["unknown", ["full", "Compact"]],
      ["non-string", [1, null] as unknown as string[]],
    ])("returns the full mobile_app link when capabilities are %s", async (_, linkCapabilities) => {
      const options = { clientDomain: "mobile", displayContext: "mobile_app", linkCapabilities } as const;
      const disabled = await createBypassLink(false, options);
      const enabled = await createBypassLink(true, options);

      expect(disabled.link).toBe(fullBypassLink);
      expect(enabled.link).toBe(disabled.link);
      expect(enabled.userContext.rowndLinkCapabilities).toBeUndefined();
    });

    it("compacts the mobile_app link and forwards the validated capability", async () => {
      const { link, userContext } = await createBypassLink(true, {
        clientDomain: "mobile",
        displayContext: "mobile_app",
        linkCapabilities: ["unknown", "compact", "compact"],
      });

      expect(link).toBe(`${mobile}/account/login?preAuthSessionId=pid&d=m&c=mobile&r=%2Fprofile&bd=1#code`);
      expect(userContext.rowndLinkCapabilities).toEqual(["compact"]);
    });

    it("uses the short path for a configured Hub host, but not the website-domain fallback", async () => {
      const options = { displayContext: "mobile_app", linkCapabilities: ["compact"] } as const;
      const configured = await createBypassLink(true, { ...options, clientDomain: "mobile" }, hub, hub);
      const fallback = await createBypassLink(true, options, hub, hub);

      expect(configured.link).toBe(`${hub}/l?preAuthSessionId=pid&d=m&c=mobile&r=%2Fprofile&bd=1#code`);
      expect(fallback.link).toBe(`${hub}/account/login?preAuthSessionId=pid&d=m&r=%2Fprofile&bd=1#code`);
    });

    it.each([undefined, "invalid", "browser"])("requires the capability for the mobile domain with display context %s", async (displayContext) => {
      const options = {
        clientDomain: "mobile",
        displayContext: displayContext as CreateMagicLinkWithConfirmationBypassInput["displayContext"],
      };
      const disabled = await createBypassLink(false, options);
      const enabled = await createBypassLink(true, options);
      const displayParam = displayContext === undefined ? "" : `&displayContext=${displayContext}`;

      expect(disabled.link).toBe(`${fullRequestLink}${displayParam}&redirectToPath=%2Fprofile&clientDomain=mobile&bypassDeviceConfirmation=true#code`);
      expect(enabled.link).toBe(disabled.link);

      const capable = await createBypassLink(true, { ...options, linkCapabilities: ["compact"] });
      expect(capable.link).toBe(`${compactRequestLink}&c=mobile&r=%2Fprofile&bd=1#code`);
    });

    it.each([
      ["browser", `${compactRequestLink}&c=web&r=%2Fprofile&bd=1#code`],
      ["mobile_app", `${fullRequestLink}&displayContext=mobile_app&redirectToPath=%2Fprofile&clientDomain=web&bypassDeviceConfirmation=true#code`],
    ] as const)("uses display context %s to gate links to a non-mobile client domain", async (displayContext, expected) => {
      const { link } = await createBypassLink(true, { clientDomain: "web", displayContext });
      expect(link).toBe(expected);
    });
  });
});
