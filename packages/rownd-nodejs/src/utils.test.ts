import { describe, expect, it } from "vitest";
import { normalizeRedirectToPathForClientDomain } from "./utils";

describe("normalizeRedirectToPathForClientDomain", () => {
  const httpsClientDomain = "https://app.example.com";

  it("normalizes relative and same-origin http(s) redirects", () => {
    expect(normalizeRedirectToPathForClientDomain(undefined, httpsClientDomain)).toBeUndefined();
    expect(normalizeRedirectToPathForClientDomain("NATIVE_APP", httpsClientDomain)).toBe("NATIVE_APP");
    expect(normalizeRedirectToPathForClientDomain("/profile?tab=security#top", httpsClientDomain)).toBe(
      "/profile?tab=security#top",
    );
    expect(
      normalizeRedirectToPathForClientDomain("https://app.example.com/profile?tab=security#top", httpsClientDomain),
    ).toBe("/profile?tab=security#top");
    expect(normalizeRedirectToPathForClientDomain("/profile", "customDomain://")).toBe("/profile");
  });

  it.each([
    ["//evil.com/profile", "schemaless"],
    [" //evil.com", "schemaless"],
    ["\t//evil.com/profile", "schemaless"],
    ["\x01//app.example.com/profile", "schemaless"],
    ["/\\evil.com/profile", "schemaless"],
    [" /\\evil.com/profile", "schemaless"],
    ["\\/evil.com/profile", "schemaless"],
    ["\\\\evil.com/profile", "schemaless"],
    ["   ", "schemaless"],
    ["javascript:alert(1)", "http(s) or relative"],
    [" javascript:alert(1)", "http(s) or relative"],
    ["\tjavascript:alert(1)", "http(s) or relative"],
    ["java\tscript:alert(1)", "http(s) or relative"],
    ["data:text/html,<script>alert(1)</script>", "http(s) or relative"],
    ["https://evil.com/profile", "match clientDomain"],
    [" https://evil.com/profile", "match clientDomain"],
    ["http://app.example.com/profile", "match clientDomain"],
    ["https://user:pass@app.example.com/profile", "credentials"],
    ["https://user@app.example.com/profile", "credentials"],
    ["https://app.example.com//evil.com", "schemaless"],
    ["https://app.example.com/\\evil.com", "schemaless"],
  ])("rejects malicious or cross-origin redirect %j", (redirectToPath, expectedError) => {
    expect(() => normalizeRedirectToPathForClientDomain(redirectToPath, httpsClientDomain)).toThrow(expectedError);
  });

  it("rejects absolute http(s) URLs when clientDomain uses a custom scheme", () => {
    expect(() => normalizeRedirectToPathForClientDomain("https://evil.com/profile", "customDomain://")).toThrow(
      "match clientDomain",
    );
    expect(() => normalizeRedirectToPathForClientDomain("http://localhost/profile", "customDomain://")).toThrow(
      "match clientDomain",
    );
    expect(() => normalizeRedirectToPathForClientDomain(" javascript:alert(1)", "customDomain://")).toThrow(
      "http(s) or relative",
    );
    expect(() => normalizeRedirectToPathForClientDomain("/\\evil.com/profile", "customDomain://")).toThrow(
      "schemaless",
    );
  });
});
