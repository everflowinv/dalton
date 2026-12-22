import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { validateIdentity } from "../../scripts/identity.mjs";

const core = JSON.parse(readFileSync(new URL("../../../scripts/standalone/cli/identity.json", import.meta.url), "utf8"));
const updateUrl = "https://github.com/example/app/releases/latest/download/app";

describe("identity updateUrl validation", () => {
  it("keeps the updateUrl a release build declares", () => {
    expect(validateIdentity({ ...core, updateUrl }).updateUrl).toBe(updateUrl);
  });

  it("omits updateUrl when absent so upstream builds remain unchanged", () => {
    expect("updateUrl" in validateIdentity(core)).toBe(false);
  });

  it.each([
    "http://github.com/example/app",
    "https://user:pass@github.com/example/app",
    "https://github.com/example/app?token=1",
    "https://github.com/example/app#frag",
    "https://github.com/example\\app",
    "",
  ])("rejects invalid updateUrl %j", (bad) => {
    expect(() => validateIdentity({ ...core, updateUrl: bad })).toThrow();
  });
});
