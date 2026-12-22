import { createHash, randomBytes } from "node:crypto";
import {
  accessSync,
  chmodSync,
  constants as fsConstants,
  mkdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { type Command, command } from "../commands/command.js";
import { CliError, Exit, unreachable } from "../errors.js";
import { CLI_NAME, updateUrl } from "../name.js";
import { print, printable } from "../output.js";
import { configDir } from "../store.js";

export const CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000;
export const AUTO_CHECK_TIMEOUT_MS = 2_000;
export const CHECK_TIMEOUT_MS = 15_000;
export const DOWNLOAD_TIMEOUT_MS = 60_000;
const MAX_REDIRECTS = 5;
const STATE_FILE = "update-check.json";

export interface UpdateDeps {
  updateUrl?: string;
  targetPath?: string;
  stateDir?: string;
  fetchImpl?: typeof fetch;
  now?: () => number;
  stdin?: NodeJS.ReadableStream & { isTTY?: boolean };
  stdout?: { isTTY?: boolean };
  stderr?: NodeJS.WritableStream & { isTTY?: boolean };
  env?: NodeJS.ProcessEnv;
}

export interface CheckResult {
  updateAvailable: boolean;
  currentSha256: string;
  latestSha256: string;
  realPath: string;
}

interface UpdateState {
  lastCheckedAt?: number;
}

function sha256Hex(data: Uint8Array): string {
  return createHash("sha256").update(data).digest("hex");
}

function sha256File(path: string): string {
  return sha256Hex(readFileSync(path));
}

function parseSha256(text: string): string {
  const match = text.trim().match(/^([0-9a-fA-F]{64})(?:\s|$)/);
  if (!match) throw new CliError("Invalid checksum response from update server.", Exit.error);
  return match[1]!.toLowerCase();
}

function assertHttpsUrl(raw: string, context: string): URL {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new CliError(`Invalid ${context}: ${raw}`, Exit.error);
  }
  if (url.protocol !== "https:") {
    throw new CliError(`Refusing non-HTTPS ${context}: ${url.protocol}//${url.host}`, Exit.error);
  }
  if (url.username || url.password) {
    throw new CliError(`Refusing ${context} with embedded credentials.`, Exit.error);
  }
  return url;
}

async function fetchHttps<T>(
  url: string,
  opts: { fetchImpl: typeof fetch; timeoutMs: number },
  read: (res: Response) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error(`Request timed out after ${opts.timeoutMs} ms`)), opts.timeoutMs);
  let at = assertHttpsUrl(url, "update URL");
  try {
    for (let hops = 0; ; hops++) {
      const res = await opts.fetchImpl(at.href, {
        method: "GET",
        redirect: "manual",
        signal: controller.signal,
        headers: { "user-agent": `${CLI_NAME}-update` },
      }).catch((e: unknown) => {
        throw unreachable(at.origin, e);
      });
      const location = res.headers.get("location");
      if (res.status < 300 || res.status > 399 || location === null) {
        if (!res.ok) {
          await res.body?.cancel().catch(() => {});
          throw new CliError(`Update request failed with HTTP ${res.status} (${at.origin}).`, Exit.error, {
            status: res.status,
          });
        }
        return await read(res).catch((e: unknown) => {
          throw e instanceof CliError ? e : unreachable(at.origin, e);
        });
      }
      await res.body?.cancel().catch(() => {});
      if (hops >= MAX_REDIRECTS) {
        throw new CliError(`Update server redirected too many times (>${MAX_REDIRECTS}).`, Exit.error);
      }
      let nextRaw: string;
      try {
        nextRaw = new URL(location, at).href;
      } catch {
        throw new CliError(`Invalid redirect location from ${at.origin}.`, Exit.error);
      }
      at = assertHttpsUrl(nextRaw, "redirect URL");
    }
  } finally {
    clearTimeout(timer);
  }
}

function readLastCheckedAt(dir: string): number {
  try {
    const parsed = JSON.parse(readFileSync(join(dir, STATE_FILE), "utf8")) as UpdateState | null;
    if (parsed && typeof parsed.lastCheckedAt === "number" && Number.isFinite(parsed.lastCheckedAt)) {
      return parsed.lastCheckedAt;
    }
  } catch {
    // Missing or unreadable state simply triggers a fresh check.
  }
  return 0;
}

/** False when the time could not be kept: without it every command would check again. */
function keepLastCheckedAt(dir: string, lastCheckedAt: number): boolean {
  const path = join(dir, STATE_FILE);
  const tmp = `${path}.${process.pid}.tmp`;
  try {
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    writeFileSync(tmp, JSON.stringify({ lastCheckedAt }), { mode: 0o600 });
    renameSync(tmp, path);
    return true;
  } catch {
    return false;
  }
}

function resolveTargetPath(targetPath: string | undefined): string {
  if (!targetPath) throw new CliError("Cannot determine the running CLI file path.", Exit.error);
  try {
    return realpathSync(targetPath);
  } catch (e) {
    throw new CliError(`Cannot resolve CLI file path (${targetPath}): ${e instanceof Error ? e.message : String(e)}`, Exit.error);
  }
}

function notWritable(realPath: string): CliError {
  return new CliError(
    `Cannot update ${realPath}: ${dirname(realPath)} is not writable. Install the new version the way you installed this one.`,
    Exit.error,
  );
}

function isWritePermissionError(e: unknown): boolean {
  const code = (e as NodeJS.ErrnoException | null)?.code;
  return code === "EACCES" || code === "EPERM" || code === "EROFS";
}

function isCI(env: NodeJS.ProcessEnv): boolean {
  const ci = env.CI?.trim().toLowerCase();
  return Boolean(ci && ci !== "false" && ci !== "0");
}

export async function checkForUpdate(
  deps: UpdateDeps = {},
  timeoutMs: number = CHECK_TIMEOUT_MS,
): Promise<CheckResult> {
  const url = deps.updateUrl ?? updateUrl;
  if (!url) throw new CliError("Updates are not configured for this build.", Exit.error);
  const realPath = resolveTargetPath(deps.targetPath ?? process.argv[1]);
  const fetchImpl = deps.fetchImpl ?? fetch;
  const currentSha256 = sha256File(realPath);
  const latestSha256 = parseSha256(await fetchHttps(`${url}.sha256`, { fetchImpl, timeoutMs }, (res) => res.text()));
  return {
    updateAvailable: latestSha256 !== currentSha256,
    currentSha256,
    latestSha256,
    realPath,
  };
}

export async function installUpdate(
  deps: UpdateDeps,
  check: CheckResult,
): Promise<void> {
  const url = deps.updateUrl ?? updateUrl;
  if (!url) throw new CliError("Updates are not configured for this build.", Exit.error);
  const realPath = check.realPath;
  const targetDir = dirname(realPath);
  try {
    accessSync(targetDir, fsConstants.W_OK);
  } catch {
    throw notWritable(realPath);
  }

  const mode = statSync(realPath).mode & 0o7777;
  const fetchImpl = deps.fetchImpl ?? fetch;
  const bytes = await fetchHttps(
    url,
    { fetchImpl, timeoutMs: DOWNLOAD_TIMEOUT_MS },
    async (res) => new Uint8Array(await res.arrayBuffer()),
  );
  const actualSha256 = sha256Hex(bytes);
  if (actualSha256 !== check.latestSha256) {
    throw new CliError(
      `SHA-256 mismatch: expected ${check.latestSha256}, got ${actualSha256}. Refusing to replace ${realPath}.`,
      Exit.error,
    );
  }

  const tmpPath = join(targetDir, `.${basename(realPath)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`);
  try {
    writeFileSync(tmpPath, bytes, { mode, flag: "wx" });
    chmodSync(tmpPath, mode);
    renameSync(tmpPath, realPath);
  } catch (e) {
    try {
      rmSync(tmpPath, { force: true });
    } catch {
      // Ignore cleanup failures.
    }
    if (isWritePermissionError(e)) {
      throw notWritable(realPath);
    }
    throw e;
  }
}

async function promptConfirm(
  input: NodeJS.ReadableStream,
  output: NodeJS.WritableStream,
  question: string,
): Promise<boolean> {
  const rl = createInterface({ input, output });
  try {
    const answer = await new Promise<string>((resolve) => {
      let settled = false;
      const done = (value: string) => {
        if (settled) return;
        settled = true;
        resolve(value);
      };
      rl.once("close", () => done(""));
      rl.question(question, done);
    });
    return /^y(es)?$/i.test(answer.trim());
  } finally {
    rl.close();
  }
}

export async function maybeAutoUpdate(
  opts: { json?: boolean } & UpdateDeps = {},
): Promise<void> {
  try {
    const url = opts.updateUrl ?? updateUrl;
    if (!url) return;
    if (opts.json) return;
    const env = opts.env ?? process.env;
    if (env.LANGALPHA_SANDBOX_CLI || isCI(env)) return;
    const stdin = opts.stdin ?? process.stdin;
    const stderr = opts.stderr ?? process.stderr;
    // Piped or captured output belongs to a script, which must not wait on a question.
    if (![stdin, opts.stdout ?? process.stdout, stderr].every((stream) => stream.isTTY)) return;

    const dir = opts.stateDir ?? configDir();
    const now = (opts.now ?? Date.now)();
    if (now - readLastCheckedAt(dir) < CHECK_INTERVAL_MS) return;

    // Record the check timestamp before network I/O so failures or declines
    // do not re-check or re-prompt for the next 24 hours.
    if (!keepLastCheckedAt(dir, now)) return;

    let check: CheckResult;
    try {
      check = await checkForUpdate({ ...opts, updateUrl: url }, AUTO_CHECK_TIMEOUT_MS);
    } catch {
      return;
    }
    if (!check.updateAvailable) return;

    const accepted = await promptConfirm(stdin, stderr, "A new version is available. Update now? [y/N] ");
    if (!accepted) return;

    try {
      await installUpdate({ ...opts, updateUrl: url }, check);
      stderr.write(`Updated ${check.realPath}.\n`);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      stderr.write(`${CLI_NAME}: ${printable(msg)}\n`);
    }
  } catch {
    // Auto-check must never interfere with the command's output or exit code.
  }
}

export function createUpdateCommand(deps: UpdateDeps = {}): Command {
  return command({
    words: ["update"],
    summary: "check for and install a newer CLI release",
    flags: {
      check: { type: "bool", help: "check for an update without installing it" },
    },
    async run({ args, json }) {
      const checkOnly = args.has("check");
      const check = await checkForUpdate(deps, CHECK_TIMEOUT_MS);
      if (!check.updateAvailable) {
        print(
          json,
          {
            updated: false,
            update_available: false,
            current_sha256: check.currentSha256,
            latest_sha256: check.latestSha256,
          },
          () => "Already up to date.",
        );
        return;
      }
      if (checkOnly) {
        print(
          json,
          {
            updated: false,
            update_available: true,
            current_sha256: check.currentSha256,
            latest_sha256: check.latestSha256,
          },
          () => `An update is available. Run \`${CLI_NAME} update\` to install it.`,
        );
        return;
      }
      await installUpdate(deps, check);
      print(
        json,
        {
          updated: true,
          update_available: true,
          path: check.realPath,
          current_sha256: check.latestSha256,
          latest_sha256: check.latestSha256,
        },
        () => `Updated ${check.realPath}.`,
      );
    },
  });
}

export const updateCommands: Command[] = updateUrl ? [createUpdateCommand()] : [];
