import { createHash } from "node:crypto";
import {
  chmodSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PassThrough, Writable } from "node:stream";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseFor, bind } from "../../src/commands/command.js";
import { COMMANDS } from "../../src/commands/index.js";
import { help } from "../../src/help.js";
import { Api } from "../../src/http.js";
import {
  CHECK_INTERVAL_MS,
  checkForUpdate,
  createUpdateCommand,
  installUpdate,
  maybeAutoUpdate,
  updateCommands,
} from "../../src/dalton/update.js";

const UPDATE_URL = "https://github.com/example/app/releases/latest/download/dalton-everflow";

function sha256(content: string | Uint8Array): string {
  return createHash("sha256").update(content).digest("hex");
}

function captureStream(isTTY: boolean) {
  let output = "";
  const stream = new Writable({
    write(chunk, _enc, cb) {
      output += chunk.toString();
      cb();
    },
  }) as Writable & { isTTY?: boolean };
  stream.isTTY = isTTY;
  return { stream, text: () => output };
}

function inputStream(isTTY: boolean, reply?: string) {
  const stream = new PassThrough() as PassThrough & { isTTY?: boolean };
  stream.isTTY = isTTY;
  if (reply !== undefined) {
    queueMicrotask(() => {
      stream.end(reply);
    });
  }
  return stream;
}

const dirs: string[] = [];
afterEach(() => {
  for (const dir of dirs.splice(0)) {
    try {
      chmodSync(dir, 0o755);
      for (const entry of readdirSync(dir)) {
        try {
          chmodSync(join(dir, entry), 0o755);
        } catch {
          // ignore
        }
      }
    } catch {
      // ignore
    }
    rmSync(dir, { recursive: true, force: true });
  }
  vi.restoreAllMocks();
});

function makeSandbox() {
  const root = mkdtempSync(join(tmpdir(), "dalton-update-test-"));
  dirs.push(root);
  const binDir = join(root, "bin");
  const stateDir = join(root, "config");
  mkdirSync(binDir, { recursive: true });
  mkdirSync(stateDir, { recursive: true });
  const realFile = join(binDir, "dalton-real");
  const linkFile = join(binDir, "dalton");
  const initialContent = "#!/usr/bin/env node\n// version 1\n";
  writeFileSync(realFile, initialContent, { mode: 0o755 });
  chmodSync(realFile, 0o755);
  symlinkSync(realFile, linkFile);
  const credsPath = join(stateDir, "credentials.json");
  const credsContent = JSON.stringify({ current: "https://example.test", servers: { "https://example.test": { kind: "pat", token: "la_pat_keep" } } });
  writeFileSync(credsPath, credsContent, { mode: 0o600 });
  return { root, binDir, stateDir, realFile, linkFile, initialContent, credsPath, credsContent };
}

function makeFakeFetch(routes: Record<string, () => Response | Promise<Response>>) {
  const calls: string[] = [];
  const fetchImpl = (async (input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    calls.push(url);
    const handler = routes[url];
    if (!handler) throw new Error(`Unexpected fetch URL: ${url}`);
    return handler();
  }) as typeof fetch;
  return { fetchImpl, calls };
}

describe("absence of updateUrl in upstream/sandbox builds", () => {
  it("exposes no update command and omits it from help", async () => {
    expect(updateCommands).toEqual([]);
    expect(COMMANDS.some((c) => c.words[0] === "update")).toBe(false);
    expect(help()).not.toMatch(/^\s+update\b/m);
  });

  it("does nothing in maybeAutoUpdate when updateUrl is absent", async () => {
    const fetchImpl = vi.fn<typeof fetch>();
    const stdin = inputStream(true, "y\n");
    const stderr = captureStream(true);
    await maybeAutoUpdate({ fetchImpl, stdin, stderr: stderr.stream, env: {} });
    expect(fetchImpl).not.toHaveBeenCalled();
    expect(stderr.text()).toBe("");
  });
});

const update = async (deps: Parameters<typeof checkForUpdate>[0] & object) => installUpdate(deps, await checkForUpdate(deps));

describe("checkForUpdate and installUpdate", () => {
  it("reports up to date when SHA-256 matches and skips binary download", async () => {
    const sb = makeSandbox();
    const { fetchImpl, calls } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () => new Response(`${sha256(sb.initialContent)}  dalton-everflow\n`, { status: 200 }),
    });

    const result = await checkForUpdate({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      fetchImpl,
    });

    expect(result.updateAvailable).toBe(false);
    expect(calls).toEqual([`${UPDATE_URL}.sha256`]);
    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);
  });

  it("updates symlink target over HTTPS redirects, preserves executable bit, and keeps credentials", async () => {
    const sb = makeSandbox();
    const nextContent = "#!/usr/bin/env node\n// version 2\n";
    const nextHash = sha256(nextContent);
    const hop1 = "https://github.com/example/app/releases/download/v2/dalton-everflow";
    const hop2 = "https://objects.githubusercontent.com/assets/dalton-everflow";
    const { fetchImpl, calls } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () => new Response(`${nextHash} *dalton-everflow\n`, { status: 200 }),
      [UPDATE_URL]: () => new Response(null, { status: 302, headers: { location: hop1 } }),
      [hop1]: () => new Response(null, { status: 302, headers: { location: hop2 } }),
      [hop2]: () => new Response(nextContent, { status: 200 }),
    });

    await update({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      fetchImpl,
    });

    expect(calls).toEqual([`${UPDATE_URL}.sha256`, UPDATE_URL, hop1, hop2]);
    expect(lstatSync(sb.linkFile).isSymbolicLink()).toBe(true);
    expect(readFileSync(sb.realFile, "utf8")).toBe(nextContent);
    expect(statSync(sb.realFile).mode & 0o777).toBe(0o755);
    expect(readdirSync(sb.binDir).sort()).toEqual(["dalton", "dalton-real"]);
    expect(readFileSync(sb.credsPath, "utf8")).toBe(sb.credsContent);
  });

  it("refuses to replace the file when downloaded SHA-256 does not match", async () => {
    const sb = makeSandbox();
    const expectedHash = sha256("expected-good-binary");
    const { fetchImpl } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () => new Response(`${expectedHash}  dalton-everflow\n`, { status: 200 }),
      [UPDATE_URL]: () => new Response("tampered-binary", { status: 200 }),
    });

    await expect(
      update({
        updateUrl: UPDATE_URL,
        targetPath: sb.linkFile,
        fetchImpl,
      }),
    ).rejects.toThrow(/SHA-256 mismatch/);

    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);
    expect(readdirSync(sb.binDir).sort()).toEqual(["dalton", "dalton-real"]);
  });

  it("refuses non-HTTPS initial URL and HTTPS-to-HTTP redirects", async () => {
    const sb = makeSandbox();
    const httpUrl = "http://example.com/dalton-everflow";
    const { fetchImpl: unusedFetch } = makeFakeFetch({});
    await expect(
      checkForUpdate({ updateUrl: httpUrl, targetPath: sb.linkFile, fetchImpl: unusedFetch }),
    ).rejects.toThrow(/non-HTTPS/i);

    const { fetchImpl: downgradeFetch } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () =>
        new Response(null, { status: 302, headers: { location: "http://objects.example.com/dalton-everflow.sha256" } }),
    });
    await expect(
      checkForUpdate({ updateUrl: UPDATE_URL, targetPath: sb.linkFile, fetchImpl: downgradeFetch }),
    ).rejects.toThrow(/non-HTTPS/i);
  });

  it("says so when target directory is not writable", async () => {
    const sb = makeSandbox();
    const nextHash = sha256("new-binary");
    const { fetchImpl } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () => new Response(`${nextHash}  dalton-everflow\n`, { status: 200 }),
    });
    chmodSync(sb.binDir, 0o555);
    // If running as root, POSIX write check always passes; skip gracefully only in that case.
    const isRoot = typeof process.getuid === "function" && process.getuid() === 0;
    if (isRoot) return;

    let errorMessage = "";
    try {
      await update({
        updateUrl: UPDATE_URL,
        targetPath: sb.linkFile,
        fetchImpl,
      });
    } catch (e) {
      errorMessage = e instanceof Error ? e.message : String(e);
    }

    expect(errorMessage).toContain("is not writable");
    expect(errorMessage).toContain(realpathSync(sb.realFile));
    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);
  });
});

describe("update command", () => {
  it("supports --check and full update", async () => {
    const sb = makeSandbox();
    const nextContent = "#!/usr/bin/env node\n// version 2\n";
    const { fetchImpl } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () => new Response(`${sha256(nextContent)}  dalton-everflow\n`, { status: 200 }),
      [UPDATE_URL]: () => new Response(nextContent, { status: 200 }),
    });
    const cmd = createUpdateCommand({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      fetchImpl,
    });
    const dummyApi = new Api({ baseUrl: "https://example.test", token: async () => undefined, renew: async () => false });

    const out: string[] = [];
    vi.spyOn(process.stdout, "write").mockImplementation((chunk: string | Uint8Array) => {
      out.push(String(chunk));
      return true;
    });

    await cmd.run({ api: dummyApi, args: bind(cmd, parseFor(cmd, ["--check"])), json: false });
    expect(out.join("")).toContain("An update is available");
    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);

    out.length = 0;
    await cmd.run({ api: dummyApi, args: bind(cmd, parseFor(cmd, [])), json: false });
    expect(out.join("")).toContain("Updated");
    expect(readFileSync(sb.realFile, "utf8")).toBe(nextContent);

    out.length = 0;
    await cmd.run({ api: dummyApi, args: bind(cmd, parseFor(cmd, [])), json: false });
    expect(out.join("")).toContain("Already up to date.");
  });
});

describe("maybeAutoUpdate", () => {
  it("skips non-TTY, --json, CI, and sandbox job environments", async () => {
    const sb = makeSandbox();
    const fetchImpl = vi.fn<typeof fetch>().mockRejectedValue(new Error("offline"));
    const baseOpts = { updateUrl: UPDATE_URL, targetPath: sb.linkFile, stateDir: sb.stateDir, fetchImpl, now: () => 1_700_000_000_000 };

    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(false), stdout: { isTTY: true }, stderr: captureStream(true).stream, env: {} });
    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(true), stdout: { isTTY: true }, stderr: captureStream(false).stream, env: {} });
    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(true), stdout: { isTTY: false }, stderr: captureStream(true).stream, env: {} });
    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(true), stdout: { isTTY: true }, stderr: captureStream(true).stream, json: true, env: {} });
    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(true), stdout: { isTTY: true }, stderr: captureStream(true).stream, env: { CI: "true" } });
    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(true), stdout: { isTTY: true }, stderr: captureStream(true).stream, env: { LANGALPHA_SANDBOX_CLI: "dalton" } });

    expect(fetchImpl).not.toHaveBeenCalled();

    // The same call from a terminal does check.
    await maybeAutoUpdate({ ...baseOpts, stdin: inputStream(true), stdout: { isTTY: true }, stderr: captureStream(true).stream, env: {} });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it("checks at most once per 24 hours and does not re-ask after declining", async () => {
    const sb = makeSandbox();
    const nextContent = "#!/usr/bin/env node\n// version 2\n";
    const { fetchImpl, calls } = makeFakeFetch({
      [`${UPDATE_URL}.sha256`]: () => new Response(`${sha256(nextContent)}  dalton-everflow\n`, { status: 200 }),
      [UPDATE_URL]: () => new Response(nextContent, { status: 200 }),
    });
    const t0 = 1_700_000_000_000;
    const stderr1 = captureStream(true);

    await maybeAutoUpdate({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      stateDir: sb.stateDir,
      fetchImpl,
      now: () => t0,
      stdin: inputStream(true, "n\n"),
      stdout: { isTTY: true },
      stderr: stderr1.stream,
      env: {},
    });
    expect(stderr1.text()).toContain("Update now? [y/N]");
    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);
    expect(calls).toHaveLength(1);

    // Within 24h: no network check and no prompt.
    const stderr2 = captureStream(true);
    await maybeAutoUpdate({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      stateDir: sb.stateDir,
      fetchImpl,
      now: () => t0 + CHECK_INTERVAL_MS - 1_000,
      stdin: inputStream(true, "y\n"),
      stdout: { isTTY: true },
      stderr: stderr2.stream,
      env: {},
    });
    expect(stderr2.text()).toBe("");
    expect(calls).toHaveLength(1);
    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);

    // After 24h: prompts again and updates on y.
    const stderr3 = captureStream(true);
    await maybeAutoUpdate({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      stateDir: sb.stateDir,
      fetchImpl,
      now: () => t0 + CHECK_INTERVAL_MS + 1_000,
      stdin: inputStream(true, "y\n"),
      stdout: { isTTY: true },
      stderr: stderr3.stream,
      env: {},
    });
    expect(stderr3.text()).toContain("Update now? [y/N]");
    expect(stderr3.text()).toContain("Updated");
    expect(readFileSync(sb.realFile, "utf8")).toBe(nextContent);
  });

  it("does not check when the check time cannot be kept", async () => {
    const sb = makeSandbox();
    const fetchImpl = vi.fn<typeof fetch>();
    await maybeAutoUpdate({
      updateUrl: UPDATE_URL,
      targetPath: sb.linkFile,
      stateDir: join(sb.credsPath, "not-a-directory"),
      fetchImpl,
      stdin: inputStream(true),
      stdout: { isTTY: true },
      stderr: captureStream(true).stream,
      env: {},
    });
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("fails silently when check request fails or times out", async () => {
    const sb = makeSandbox();
    const fetchImpl = vi.fn<typeof fetch>().mockRejectedValue(new Error("network down"));
    const stderr = captureStream(true);

    await expect(
      maybeAutoUpdate({
        updateUrl: UPDATE_URL,
        targetPath: sb.linkFile,
        stateDir: sb.stateDir,
        fetchImpl,
        now: () => 1_700_000_000_000,
        stdin: inputStream(true),
        stdout: { isTTY: true },
        stderr: stderr.stream,
        env: {},
      }),
    ).resolves.toBeUndefined();

    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(stderr.text()).toBe("");
    expect(readFileSync(sb.realFile, "utf8")).toBe(sb.initialContent);
  });
});
