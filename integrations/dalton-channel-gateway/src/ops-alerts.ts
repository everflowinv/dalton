/**
 * Loopback ops alerts for the host watchdog and admin test dispatch.
 *
 * Targets are resolved via OpsAlertTargetResolver (backend internal API with
 * 30s memory cache, 2s timeout, local `ops-alerts.targets-cache.json` snapshot,
 * and `ops-alerts.json` fallback). Built-in default messages exist for
 * `backend_down` and `backend_recovered` and may be overridden via
 * `ops-alerts.json`.
 */

import { randomBytes } from "node:crypto";
import { chmod, mkdir, readFile, rename, unlink, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";

const LOOPBACK = new Set(["127.0.0.1", "::1", "::ffff:127.0.0.1"]);
const ALLOWED_BODY_KEYS = new Set(["code", "detail", "provider", "models"]);
export const DEFAULT_FIXED_MESSAGES: Readonly<Record<string, string>> = {
  backend_down: "Dalton 后端服务不可用，请检查后端进程与依赖服务状态。",
  backend_recovered: "Dalton 后端服务已恢复正常。",
};
export const DEFAULT_DETAIL_TEMPLATES: Readonly<Record<string, string>> = {
  backup_failed: "Dalton 备份失败：{detail}",
  model_unavailable: "Dalton 模型可用性告警：{detail}",
  model_released: "订阅已开放 {provider} 的 {models}，核对档位后将其设为可见并去掉 awaiting_release 标记",
  monitor_publish_failed: "Dalton 看板发布告警：{detail}",
  host_monitor_alert: "Dalton 宿主机监控告警：{detail}",
  redis_diag_p1: "Dalton Redis P1 告警：{detail}",
  redis_diag_p2: "Dalton Redis P2 性能下降告警：{detail}",
  redis_diag_p3: "Dalton Redis P3 预警：{detail}",
};
export const DETAIL_ALERT_CODES: ReadonlySet<string> = new Set(
  Object.keys(DEFAULT_DETAIL_TEMPLATES),
);
export const ALERT_CODES: ReadonlySet<string> = new Set([
  ...Object.keys(DEFAULT_FIXED_MESSAGES),
  ...Object.keys(DEFAULT_DETAIL_TEMPLATES),
]);
export const ALLOWED_MESSAGE_KEYS: ReadonlySet<string> = new Set(ALERT_CODES);
export const MAX_OPS_ALERT_TARGETS = 10;
export const OPS_ALERT_TARGETS_CACHE_TTL_MS = 30_000;
export const OPS_ALERT_TARGETS_FETCH_TIMEOUT_MS = 2_000;
export const OPS_ALERT_TARGETS_REFRESH_INTERVAL_MS = 5 * 60 * 1000;
export const OPS_ALERT_TARGETS_CACHE_FILENAME = "ops-alerts.targets-cache.json";
const DEFAULT_TEST_MESSAGE_TEXT =
  "Dalton 运维通知测试：已连通，这里可以正常收到系统和任务异常提醒。";
// The test message body is fixed here; callers name only the target.
const ALLOWED_TEST_BODY_KEYS = new Set(["target"]);

const FEISHU_CHAT_TARGET_RE = /^feishu:chat:oc_[A-Za-z0-9_-]{3,128}$/;
const FEISHU_USER_TARGET_RE = /^feishu:user:ou_[A-Za-z0-9_-]{3,128}$/;
const DISCORD_CHANNEL_TARGET_RE = /^discord:channel:[0-9]{5,32}$/;
const DISCORD_USER_TARGET_RE = /^discord:user:[0-9]{5,32}$/;
const WEIXIN_USER_TARGET_RE = /^weixin:user:[^\s:]{1,255}$/;
const MAX_BACKUP_DETAIL_CHARS = 300;
const MAX_MODEL_UNAVAILABLE_DETAIL_CHARS = 600;
const MAX_REDIS_DIAG_DETAIL_CHARS = 600;

export interface OpsAlertSender {
  (targetAddress: string, text: string): Promise<{ messageId: string }>;
}

export interface OpsAlertResult {
  status: number;
  data: Record<string, unknown>;
}

function isPlainRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === "object" && val !== null && !Array.isArray(val);
}

export function isLoopbackAddress(address: string | undefined): boolean {
  return typeof address === "string" && LOOPBACK.has(address);
}

function invalidConfig(): OpsAlertResult {
  return {
    status: 503,
    data: {
      ok: false,
      code: "ops_alerts_unconfigured",
      message: "Ops alert configuration is missing or invalid.",
    },
  };
}

export function isValidOpsAlertTarget(value: string): boolean {
  if (
    typeof value !== "string" ||
    value.length === 0 ||
    // eslint-disable-next-line no-control-regex
    /[\x00-\x1f\x7f]/.test(value)
  ) {
    return false;
  }
  return (
    FEISHU_CHAT_TARGET_RE.test(value) ||
    FEISHU_USER_TARGET_RE.test(value) ||
    DISCORD_CHANNEL_TARGET_RE.test(value) ||
    DISCORD_USER_TARGET_RE.test(value) ||
    WEIXIN_USER_TARGET_RE.test(value)
  );
}

function normalizeOpsAlertTargets(raw: unknown): string[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (typeof item !== "string") {
      continue;
    }
    const trimmed = item.trim();
    if (!trimmed || seen.has(trimmed) || !isValidOpsAlertTarget(trimmed)) {
      continue;
    }
    seen.add(trimmed);
    out.push(trimmed);
    if (out.length >= MAX_OPS_ALERT_TARGETS) {
      break;
    }
  }
  return out;
}

export interface OpsAlertTargetsBackendResponse {
  ok: boolean;
  revision: number;
  configured: boolean;
  targets: string[];
}

export type OpsAlertTargetsFetcher = (options: {
  signal: AbortSignal;
}) => Promise<OpsAlertTargetsBackendResponse>;

export type OpsAlertTargetSource =
  | "backend"
  | "memory"
  | "memory_fallback"
  | "cache_file_fallback"
  | "file_unconfigured"
  | "file_fallback";

export interface ResolvedOpsAlertTargets {
  targets: string[];
  source: OpsAlertTargetSource;
}

export function resolveTargetsCachePath(configPath: string | undefined): string | null {
  const trimmed = (configPath ?? "").trim();
  if (trimmed) {
    return join(dirname(trimmed), OPS_ALERT_TARGETS_CACHE_FILENAME);
  }
  return null;
}

export function createBackendOpsAlertTargetsFetcher(options: {
  backendUrl: string;
  serviceToken: string;
  fetchImpl?: typeof fetch;
}): OpsAlertTargetsFetcher {
  const baseUrl = options.backendUrl.trim().replace(/\/+$/, "");
  const serviceToken = options.serviceToken.trim();
  const fetchFn = options.fetchImpl ?? fetch;

  return async ({ signal }) => {
    const resp = await fetchFn(
      `${baseUrl}/api/v1/dalton/channels/internal/ops-alert-targets`,
      {
        method: "GET",
        headers: {
          "X-Service-Token": serviceToken,
          Accept: "application/json",
        },
        signal,
      },
    );
    if (!resp.ok) {
      throw new Error(`ops-alert-targets HTTP ${resp.status}`);
    }
    const parsed = (await resp.json()) as unknown;
    if (
      !isPlainRecord(parsed) ||
      parsed.ok !== true ||
      typeof parsed.configured !== "boolean" ||
      !Array.isArray(parsed.targets)
    ) {
      throw new Error("Invalid ops-alert-targets payload");
    }
    const revision =
      typeof parsed.revision === "number" && Number.isFinite(parsed.revision)
        ? Math.trunc(parsed.revision)
        : 0;
    return {
      ok: true,
      revision,
      configured: parsed.configured,
      targets: normalizeOpsAlertTargets(parsed.targets),
    };
  };
}

interface TargetsCacheFilePayload {
  revision: number;
  configured: boolean;
  targets: string[];
  updated_at: string;
}

type RefreshOutcome =
  | { ok: true; configured: boolean; targets: string[] }
  | { ok: false };

export class OpsAlertTargetResolver {
  private readonly cachePath: string | null;
  private readonly fetcher?: OpsAlertTargetsFetcher;
  private readonly ttlMs: number;
  private readonly timeoutMs: number;
  private readonly nowFn: () => number;

  private memoryCache: {
    configured: boolean;
    revision: number;
    targets: string[];
    fetchedAtMs: number;
  } | null = null;
  private lastSuccessConfigured: {
    revision: number;
    targets: string[];
  } | null = null;
  private lastSuccessUnconfigured = false;
  private latestRevision: number | null = null;
  private lastWrittenSnapshot: {
    revision: number;
    configured: boolean;
    targetsKey: string;
  } | null = null;
  private inFlightRefresh: Promise<RefreshOutcome> | null = null;

  constructor(options: {
    configPath?: string;
    cachePath?: string;
    fetcher?: OpsAlertTargetsFetcher;
    ttlMs?: number;
    timeoutMs?: number;
    nowFn?: () => number;
  }) {
    this.cachePath =
      options.cachePath?.trim() || resolveTargetsCachePath(options.configPath);
    this.fetcher = options.fetcher;
    this.ttlMs = options.ttlMs ?? OPS_ALERT_TARGETS_CACHE_TTL_MS;
    this.timeoutMs = options.timeoutMs ?? OPS_ALERT_TARGETS_FETCH_TIMEOUT_MS;
    this.nowFn = options.nowFn ?? Date.now;
  }

  getCachePath(): string | null {
    return this.cachePath;
  }

  async refresh(): Promise<void> {
    if (!this.fetcher) {
      return;
    }
    try {
      await this.runSingleFlightRefresh();
    } catch {
      // Best-effort background refresh; ignore failures.
    }
  }

  async warmup(): Promise<void> {
    await this.refresh();
  }

  private async readCacheFile(): Promise<{
    configured: boolean;
    targets: string[];
  } | null> {
    if (!this.cachePath) {
      return null;
    }
    try {
      const raw = await readFile(this.cachePath, "utf8");
      const parsed = JSON.parse(raw) as unknown;
      if (
        !isPlainRecord(parsed) ||
        typeof parsed.configured !== "boolean" ||
        !Array.isArray(parsed.targets)
      ) {
        return null;
      }
      return {
        configured: parsed.configured,
        targets: normalizeOpsAlertTargets(parsed.targets),
      };
    } catch {
      return null;
    }
  }

  private async writeCacheFileAtomic(payload: TargetsCacheFilePayload): Promise<void> {
    if (!this.cachePath) {
      return;
    }
    const targetsKey = payload.targets.join("\n");
    if (
      this.lastWrittenSnapshot &&
      this.lastWrittenSnapshot.revision === payload.revision &&
      this.lastWrittenSnapshot.configured === payload.configured &&
      this.lastWrittenSnapshot.targetsKey === targetsKey
    ) {
      return;
    }
    const dir = dirname(this.cachePath);
    const tmpPath = `${this.cachePath}.tmp.${process.pid}.${randomBytes(8).toString("hex")}`;
    try {
      await mkdir(dir, { recursive: true });
      await writeFile(tmpPath, `${JSON.stringify(payload, null, 2)}\n`, {
        encoding: "utf8",
        mode: 0o600,
        flag: "wx",
      });
      await chmod(tmpPath, 0o600);
      await rename(tmpPath, this.cachePath);
      this.lastWrittenSnapshot = {
        revision: payload.revision,
        configured: payload.configured,
        targetsKey,
      };
    } catch {
      try {
        await unlink(tmpPath);
      } catch {
        // Ignore cleanup errors.
      }
    }
  }

  private runSingleFlightRefresh(): Promise<RefreshOutcome> {
    if (this.inFlightRefresh) {
      return this.inFlightRefresh;
    }
    const task = this.doRefreshFromBackend().finally(() => {
      if (this.inFlightRefresh === task) {
        this.inFlightRefresh = null;
      }
    });
    this.inFlightRefresh = task;
    return task;
  }

  private async doRefreshFromBackend(): Promise<RefreshOutcome> {
    if (!this.fetcher) {
      return { ok: false };
    }
    try {
      const signal = AbortSignal.timeout(this.timeoutMs);
      const resp = await this.fetcher({ signal });
      const now = this.nowFn();
      if (this.latestRevision !== null && resp.revision < this.latestRevision) {
        if (this.memoryCache) {
          return {
            ok: true,
            configured: this.memoryCache.configured,
            targets: [...this.memoryCache.targets],
          };
        }
        if (this.lastSuccessConfigured !== null) {
          return {
            ok: true,
            configured: true,
            targets: [...this.lastSuccessConfigured.targets],
          };
        }
        return { ok: false };
      }
      const targets = normalizeOpsAlertTargets(resp.targets);
      this.latestRevision = resp.revision;
      if (resp.configured) {
        this.memoryCache = {
          configured: true,
          revision: resp.revision,
          targets,
          fetchedAtMs: now,
        };
        this.lastSuccessConfigured = {
          revision: resp.revision,
          targets,
        };
        this.lastSuccessUnconfigured = false;
        await this.writeCacheFileAtomic({
          revision: resp.revision,
          configured: true,
          targets,
          updated_at: new Date(now).toISOString(),
        });
        return { ok: true, configured: true, targets: [...targets] };
      }
      this.memoryCache = {
        configured: false,
        revision: resp.revision,
        targets: [],
        fetchedAtMs: now,
      };
      this.lastSuccessConfigured = null;
      // Remembered in memory too: if the snapshot write below fails, a later
      // backend outage must not resurrect the targets the admin just cleared.
      this.lastSuccessUnconfigured = true;
      await this.writeCacheFileAtomic({
        revision: resp.revision,
        configured: false,
        targets: [],
        updated_at: new Date(now).toISOString(),
      });
      return { ok: true, configured: false, targets: [] };
    } catch {
      return { ok: false };
    }
  }

  async resolve(
    fileTargetsOrLoader:
      | readonly string[]
      | (() => Promise<readonly string[]>),
    options?: { skipBackendFetch?: boolean },
  ): Promise<ResolvedOpsAlertTargets> {
    const loadFileTargets = async (): Promise<string[]> => {
      if (typeof fileTargetsOrLoader === "function") {
        return [...(await fileTargetsOrLoader())];
      }
      return [...fileTargetsOrLoader];
    };

    const now = this.nowFn();
    if (this.memoryCache && now - this.memoryCache.fetchedAtMs < this.ttlMs) {
      if (this.memoryCache.configured) {
        return { targets: [...this.memoryCache.targets], source: "memory" };
      }
      return { targets: await loadFileTargets(), source: "file_unconfigured" };
    }

    if (this.fetcher && !options?.skipBackendFetch) {
      const refreshed = await this.runSingleFlightRefresh();
      if (refreshed.ok) {
        if (refreshed.configured) {
          return { targets: [...refreshed.targets], source: "backend" };
        }
        return { targets: await loadFileTargets(), source: "file_unconfigured" };
      }
    }

    // Fallback 1: last successful configured targets held in memory (ignoring TTL).
    if (this.lastSuccessConfigured !== null) {
      return {
        targets: [...this.lastSuccessConfigured.targets],
        source: "memory_fallback",
      };
    }

    if (this.lastSuccessUnconfigured) {
      return { targets: await loadFileTargets(), source: "file_unconfigured" };
    }

    // Fallback 2: cold-start local snapshot `ops-alerts.targets-cache.json`.
    const cached = await this.readCacheFile();
    if (cached && cached.configured) {
      return {
        targets: [...cached.targets],
        source: "cache_file_fallback",
      };
    }

    // Fallback 3: `ops-alerts.json` file targets (when backend never returned a configured list).
    return {
      targets: await loadFileTargets(),
      source: "file_fallback",
    };
  }
}

function buildDefaultMessages(): Record<string, string> {
  return {
    ...DEFAULT_FIXED_MESSAGES,
    ...DEFAULT_DETAIL_TEMPLATES,
  };
}

async function readOpsAlertFileRaw(
  configPath: string | undefined,
): Promise<Record<string, unknown> | null> {
  const path = (configPath ?? "").trim();
  if (!path) {
    return null;
  }
  try {
    const raw = await readFile(path, "utf8");
    const parsed = JSON.parse(raw) as unknown;
    return isPlainRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

async function loadOpsAlertFileTargets(
  configPath: string | undefined,
): Promise<string[]> {
  const parsed = await readOpsAlertFileRaw(configPath);
  if (!parsed || !Array.isArray(parsed.targets)) {
    return [];
  }
  return normalizeOpsAlertTargets(parsed.targets);
}

async function loadOpsAlertMessages(
  configPath: string | undefined,
): Promise<Record<string, string>> {
  const messages = buildDefaultMessages();
  const parsed = await readOpsAlertFileRaw(configPath);
  if (!parsed || !isPlainRecord(parsed.messages)) {
    return messages;
  }
  for (const [code, text] of Object.entries(parsed.messages)) {
    if (!ALLOWED_MESSAGE_KEYS.has(code)) {
      continue;
    }
    if (typeof text === "string" && text.trim().length > 0) {
      messages[code] = text;
    }
  }
  return messages;
}

export function sanitizeAlertDetail(raw: string, maxChars: number): string {
  // Replace line breaks/tabs with spaces and strip remaining ASCII control characters.
  const withoutControls = raw
    .replace(/[\r\n\t]+/g, " ")
    // eslint-disable-next-line no-control-regex
    .replace(/[\x00-\x1f\x7f]/g, "")
    .trim();
  return Array.from(withoutControls).slice(0, maxChars).join("");
}

export function sanitizeBackupAlertDetail(raw: string): string {
  return sanitizeAlertDetail(raw, MAX_BACKUP_DETAIL_CHARS);
}

function renderDetailAlertMessage(template: string, rawDetail: string, maxChars: number): string {
  const detail = sanitizeAlertDetail(rawDetail, maxChars) || "未知原因";
  if (template.includes("{detail}")) {
    return template.replaceAll("{detail}", () => detail);
  }
  return `${template}：${detail}`;
}

function renderModelReleasedMessage(
  template: string,
  rawProvider: unknown,
  rawModels: unknown,
  rawDetail: unknown,
  maxChars: number,
): string {
  const detailStr = typeof rawDetail === "string" ? rawDetail : "";
  const colonIdx = detailStr.indexOf(":");
  const fallbackProvider = colonIdx > 0 ? detailStr.slice(0, colonIdx) : "";
  const fallbackModels = colonIdx > 0 ? detailStr.slice(colonIdx + 1) : detailStr;
  const provider =
    sanitizeAlertDetail(typeof rawProvider === "string" ? rawProvider : fallbackProvider, 120) ||
    "未知订阅";
  const models =
    sanitizeAlertDetail(typeof rawModels === "string" ? rawModels : fallbackModels, maxChars) ||
    "未知模型";
  if (template.includes("{provider}") || template.includes("{models}")) {
    return template
      .replaceAll("{provider}", () => provider)
      .replaceAll("{models}", () => models);
  }
  const combined = detailStr || `${provider}: ${models}`;
  return renderDetailAlertMessage(template, combined, maxChars);
}

export async function handleOpsAlert(options: {
  body: unknown;
  remoteAddress: string | undefined;
  configPath: string | undefined;
  sendPlainText: OpsAlertSender | undefined;
  targetResolver?: OpsAlertTargetResolver;
  skipBackendFetch?: boolean;
}): Promise<OpsAlertResult> {
  if (!isLoopbackAddress(options.remoteAddress)) {
    return {
      status: 403,
      data: {
        ok: false,
        code: "not_loopback",
        message: "Ops alerts accept only a loopback client.",
      },
    };
  }
  if (!isPlainRecord(options.body)) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: "Request body must be a JSON object.",
      },
    };
  }
  const extra = Object.keys(options.body).filter((key) => !ALLOWED_BODY_KEYS.has(key));
  const code = typeof options.body.code === "string" ? options.body.code.trim() : "";
  if (extra.length > 0 || !ALERT_CODES.has(code)) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: `code must be ${[...ALERT_CODES].join(", ")}.`,
      },
    };
  }
  if (!DETAIL_ALERT_CODES.has(code) && options.body.detail !== undefined) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: `detail is only supported for ${[...DETAIL_ALERT_CODES].join(", ")}.`,
      },
    };
  }
  if (
    code !== "model_released" &&
    (options.body.provider !== undefined || options.body.models !== undefined)
  ) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: "provider and models are only supported for model_released.",
      },
    };
  }
  if (
    DETAIL_ALERT_CODES.has(code) &&
    options.body.detail !== undefined &&
    typeof options.body.detail !== "string"
  ) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: "detail must be a string.",
      },
    };
  }
  if (
    code === "model_released" &&
    ((options.body.provider !== undefined && typeof options.body.provider !== "string") ||
      (options.body.models !== undefined && typeof options.body.models !== "string"))
  ) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: "provider and models must be strings.",
      },
    };
  }
  if (typeof options.sendPlainText !== "function") {
    return invalidConfig();
  }
  const loadFileTargets = () => loadOpsAlertFileTargets(options.configPath);
  const resolved = options.targetResolver
    ? await options.targetResolver.resolve(loadFileTargets, {
        skipBackendFetch: options.skipBackendFetch,
      })
    : { targets: await loadFileTargets(), source: "file_fallback" as const };
  if (resolved.targets.length === 0) {
    return invalidConfig();
  }
  const config = {
    targets: resolved.targets,
    messages: await loadOpsAlertMessages(options.configPath),
  };
  let text: string;
  if (code === "model_released") {
    text = renderModelReleasedMessage(
      config.messages[code] ?? DEFAULT_DETAIL_TEMPLATES[code],
      options.body.provider,
      options.body.models,
      options.body.detail,
      MAX_MODEL_UNAVAILABLE_DETAIL_CHARS,
    );
  } else if (DETAIL_ALERT_CODES.has(code)) {
    const maxChars =
      code === "model_unavailable" || code === "monitor_publish_failed"
        ? MAX_MODEL_UNAVAILABLE_DETAIL_CHARS
        : code.startsWith("redis_diag_")
          ? MAX_REDIS_DIAG_DETAIL_CHARS
          : MAX_BACKUP_DETAIL_CHARS;
    text = renderDetailAlertMessage(
      config.messages[code] ?? DEFAULT_DETAIL_TEMPLATES[code],
      typeof options.body.detail === "string" ? options.body.detail : "",
      maxChars,
    );
  } else {
    const configured = config.messages[code];
    if (typeof configured !== "string" || configured.trim().length === 0) {
      return invalidConfig();
    }
    text = configured;
  }
  const results: Array<Record<string, unknown>> = [];
  let anyFailed = false;
  let anySucceeded = false;
  for (const target of config.targets) {
    try {
      const sent = await options.sendPlainText(target, text);
      anySucceeded = true;
      results.push({
        target,
        ok: true,
        message_id: sent.messageId,
      });
    } catch (err) {
      anyFailed = true;
      results.push({
        target,
        ok: false,
        error: err instanceof Error ? err.name : "Error",
      });
    }
  }
  if (!anySucceeded) {
    return {
      status: 502,
      data: {
        ok: false,
        any_succeeded: false,
        code,
        message: "All ops alert sends failed.",
        results,
      },
    };
  }
  return {
    status: 200,
    data: {
      ok: true,
      any_succeeded: true,
      ...(anyFailed ? { partial_failure: true } : {}),
      code,
      results,
    },
  };
}

export async function handleOpsAlertTest(options: {
  body: unknown;
  sendPlainText: OpsAlertSender | undefined;
}): Promise<OpsAlertResult> {
  if (!isPlainRecord(options.body)) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: "Request body must be a JSON object.",
      },
    };
  }
  const extra = Object.keys(options.body).filter(
    (key) => !ALLOWED_TEST_BODY_KEYS.has(key),
  );
  if (extra.length > 0) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_request",
        message: "Request body contains unsupported fields.",
      },
    };
  }
  const target =
    typeof options.body.target === "string" ? options.body.target.trim() : "";
  if (!isValidOpsAlertTarget(target)) {
    return {
      status: 400,
      data: {
        ok: false,
        code: "invalid_target",
        message: "Invalid ops alert target format.",
      },
    };
  }
  if (typeof options.sendPlainText !== "function") {
    return invalidConfig();
  }
  try {
    const sent = await options.sendPlainText(target, DEFAULT_TEST_MESSAGE_TEXT);
    return {
      status: 200,
      data: {
        ok: true,
        target,
        message_id: sent.messageId,
      },
    };
  } catch (err) {
    return {
      status: 502,
      data: {
        ok: false,
        target,
        code: "send_failed",
        error: err instanceof Error ? err.name : "Error",
        message: err instanceof Error ? err.message : "Failed to send test alert.",
      },
    };
  }
}
