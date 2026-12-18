import { api, ApiError } from '@/api/client';
import { apiErrorObject, apiErrorStatus } from '@/api/errors';
import type { DaltonProfile } from '@/config/brand';

export type CredentialSource = 'env' | 'saved' | 'unset';

export type DeploymentFieldInputKind =
  | 'secret'
  | 'secret_list'
  | 'text'
  | 'url'
  | 'boolean'
  | 'boolean_one'
  | 'select'
  | 'textarea';

export type DeploymentRestartKind =
  | 'none'
  | 'next_turn'
  | 'new_sandbox'
  | 'rebuild_edge'
  | 'sandbox_hint'
  | 'gateway_hint'
  | 'transcription_hint';

export type CloudSandboxProvider = 'daytona' | 'e2b';
export type SandboxProviderOption = 'docker' | CloudSandboxProvider;
export type EmbeddingProviderOption = 'openai' | 'gemini';
export type SearchProviderRouteStatus = 'primary' | 'selectable' | 'standby';

export type DeploymentFieldOwner =
  | { kind: 'platform'; predicate?: string }
  | { kind: 'capability'; capabilities: string[]; predicate?: string }
  | { kind: 'plugin'; plugins: string[] }
  | { kind: 'web_provider'; provider: string }
  | { kind: 'llm_provider'; provider: string };

export interface SearchProviderRouteInfo {
  display_name: string;
  primary: boolean;
  selectable: boolean;
  status: SearchProviderRouteStatus;
}

export interface SearchRoutingStatus {
  configured_search_api: string;
  primary_provider: string | null;
  primary_display_name: string | null;
  providers: Record<string, SearchProviderRouteInfo>;
}

export interface FirecrawlPoolSlotInfo {
  slot: number;
  key: string;
  configured: boolean;
  revision?: number;
}

export type FirecrawlKeyPoolItem =
  | { keep_slot: number; source_revision: number }
  | { value: string };

export interface DeploymentSettingField {
  name: string;
  section: string;
  label_zh: string;
  label_en: string;
  secret: boolean;
  credential_group: string | null;
  pair_with: string | null;
  input_kind: DeploymentFieldInputKind;
  requires_restart: DeploymentRestartKind | string;
  test_kind: string | null;
  owner?: DeploymentFieldOwner;
  owner_enabled?: boolean;
  configured: boolean;
  source: CredentialSource;
  readonly: boolean;
  updated_at: string | null;
  value?: string | null;
  effective_value?: boolean;
  locked_by_env_key?: string | null;
  value_error?: string | null;
  slot_count?: number;
  slots?: FirecrawlPoolSlotInfo[];
  max_web_slots?: number;
  env_exceeds_web_limit?: boolean;
  pool_warning?: string | null;
}

export interface DeploymentSettingsResponse {
  profile: DaltonProfile;
  revision: number;
  applied_revision?: number;
  pending_apply?: boolean;
  encryption_configured: boolean;
  fields: DeploymentSettingField[];
  redirect_uris: {
    google: string;
    feishu: string;
  };
  feishu_events_url: string;
  google_redirect_uri_eligible: boolean;
  google_redirect_uri_reason: string | null;
  required_cloud_providers?: CloudSandboxProvider[];
  existing_cloud_computer_counts?: Partial<Record<CloudSandboxProvider, number>>;
  search_routing?: SearchRoutingStatus;
  channel_subordinate_switch_states?: Record<string, boolean>;
  model_catalog_available?: boolean;
  whisper_worker_eligible?: boolean;
  /** What an empty field falls back to on this install. */
  defaults?: {
    brand_name?: string;
    timezone?: string;
    embedding_provider?: string;
  };
}

export interface DeploymentSettingsKeyPoolsPayload {
  firecrawl_keys?: FirecrawlKeyPoolItem[] | null;
}

export interface DeploymentSettingsUpdatePayload {
  expected_revision: number;
  values: Record<string, string | boolean | null>;
  key_pools?: DeploymentSettingsKeyPoolsPayload;
  confirm_url_rebind?: boolean;
  confirm_cloud_key_rotation?: boolean;
}

export interface DeploymentSettingsUpdateResponse {
  revision: number;
  changed: string[];
  pending_apply: boolean;
  warnings: string[];
}

export type StaticProbeTarget =
  | 'google_oauth'
  | 'feishu_app'
  | 'fmp'
  | 'tavily'
  | 'serper'
  | 'exa'
  | 'bocha'
  | 'parallel'
  | 'firecrawl_keys'
  | 'daytona'
  | 'e2b'
  | 'plugin_marketplace'
  | 'discord_bot'
  | 'embedding'
  | 'whisper_asr';

export type ProbeTarget = StaticProbeTarget | `${string}_llm`;

export type ProbeVerdict =
  | 'valid'
  | 'invalid_credentials'
  | 'network_error'
  | 'rate_limited'
  | 'format_invalid';

export interface DeploymentCredentialProbeResponse {
  ok: boolean;
  network_reachable: boolean;
  credentials_valid: boolean | null;
  verdict: ProbeVerdict;
  detail_code: string;
}

export interface DeploymentValidationErrorItem {
  setting_name: string;
  reason: string;
  provider?: string;
}

export interface ParsedDeploymentSettingsError {
  status: number | null;
  code: string | null;
  currentRevision?: number;
  settingName?: string;
  affectedComputers?: number;
  reasons: string[];
  errors: DeploymentValidationErrorItem[];
  isTimeout: boolean;
  isNetworkError: boolean;
}

export interface TestDeploymentCredentialsOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
  expectedRevision?: number;
  slot?: number;
  confirmUrlRebind?: boolean;
  capabilityDrafts?: Record<string, boolean>;
}

export const DEPLOYMENT_SETTINGS_ENDPOINT = '/api/v1/dalton/deployment-settings';
export const ADMIN_INTEGRATIONS_HELP_URL = '/help/get-started/admin-integrations/';
/** End-to-end browser timeout for credential probes (exceeds the backend 10s total probe budget). */
export const PROBE_REQUEST_TIMEOUT_MS = 12_000;

export async function fetchDeploymentSettings(): Promise<DeploymentSettingsResponse> {
  const { data } = await api.get<DeploymentSettingsResponse>(DEPLOYMENT_SETTINGS_ENDPOINT);
  return data;
}

export async function updateDeploymentSettings(
  payload: DeploymentSettingsUpdatePayload,
): Promise<DeploymentSettingsUpdateResponse> {
  const { data } = await api.put<DeploymentSettingsUpdateResponse>(
    DEPLOYMENT_SETTINGS_ENDPOINT,
    payload,
  );
  return data;
}

export async function testDeploymentCredentials(
  target: ProbeTarget,
  values: Record<string, string | null> = {},
  options: TestDeploymentCredentialsOptions = {},
): Promise<DeploymentCredentialProbeResponse> {
  const timeoutMs = options.timeoutMs ?? PROBE_REQUEST_TIMEOUT_MS;
  const ctrl = new AbortController();
  const callerSignal = options.signal;
  let timedOut = false;

  const onCallerAbort = () => ctrl.abort();
  if (callerSignal?.aborted) {
    ctrl.abort();
  } else {
    callerSignal?.addEventListener('abort', onCallerAbort, { once: true });
  }

  if (ctrl.signal.aborted) {
    callerSignal?.removeEventListener('abort', onCallerAbort);
    throw new ApiError('canceled', 'ERR_CANCELED');
  }

  let timer: ReturnType<typeof setTimeout> | undefined;

  // Enforce a single end-to-end budget from click across token lookup, HTTP send, 401 refresh, and replay.
  const abortPromise = new Promise<never>((_resolve, reject) => {
    ctrl.signal.addEventListener(
      'abort',
      () => {
        reject(
          timedOut
            ? new ApiError(`timeout of ${timeoutMs}ms exceeded`, 'ECONNABORTED')
            : new ApiError('canceled', 'ERR_CANCELED'),
        );
      },
      { once: true },
    );
  });

  if (timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      ctrl.abort();
    }, timeoutMs);
  }

  const requestBody: Record<string, unknown> = { target, values };
  if (options.capabilityDrafts && Object.keys(options.capabilityDrafts).length > 0) {
    requestBody.capability_drafts = options.capabilityDrafts;
  }
  if (options.expectedRevision !== undefined) {
    requestBody.expected_revision = options.expectedRevision;
  }
  if (options.slot !== undefined) {
    requestBody.slot = options.slot;
  }
  if (options.confirmUrlRebind) {
    requestBody.confirm_url_rebind = true;
  }

  // Share the abort controller so `api.post` cancels active HTTP sends and suppresses late 401 replays.
  const requestPromise = api.post<DeploymentCredentialProbeResponse>(
    `${DEPLOYMENT_SETTINGS_ENDPOINT}/test`,
    requestBody,
    {
      timeout: timeoutMs,
      signal: ctrl.signal,
    },
  );
  // Absorb late rejections from an abandoned auth refresh once the total deadline has settled the caller.
  requestPromise.catch(() => undefined);

  try {
    const { data } = await Promise.race([requestPromise, abortPromise]);
    return data;
  } catch (err) {
    if (timedOut) {
      throw new ApiError(`timeout of ${timeoutMs}ms exceeded`, 'ECONNABORTED');
    }
    throw err;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    callerSignal?.removeEventListener('abort', onCallerAbort);
  }
}

/**
 * Extract structured error codes from a failed deployment settings API call without leaking
 * input values. Status and a `detail.code` come from the shared readers in `api/errors`; the
 * settings routes put their own `code`, `current_revision` and `errors` list at the top of
 * the body, which those readers do not cover.
 */
export function parseDeploymentSettingsError(err: unknown): ParsedDeploymentSettingsError {
  const apiErr = err instanceof ApiError ? err : null;
  const data = apiErr?.response?.data;
  const body = (data && typeof data === 'object' ? data : {}) as Record<string, unknown>;
  const text = (v: unknown) => (typeof v === 'string' && v ? v : undefined);
  const num = (v: unknown) => (typeof v === 'number' ? v : undefined);

  const errors: DeploymentValidationErrorItem[] = [];
  for (const item of Array.isArray(body.errors) ? body.errors : []) {
    const rec = (item && typeof item === 'object' ? item : {}) as Record<string, unknown>;
    if (typeof rec.reason !== 'string') continue;
    errors.push({
      setting_name: typeof rec.setting_name === 'string' ? rec.setting_name : '_body',
      reason: rec.reason,
      ...(typeof rec.provider === 'string' ? { provider: rec.provider } : {}),
    });
  }

  return {
    status: apiErr?.response ? apiErrorStatus(apiErr) : null,
    code: text(body.code) ?? text(apiErrorObject(apiErr)?.code) ?? null,
    currentRevision: num(body.current_revision),
    settingName: typeof body.setting_name === 'string' ? body.setting_name : undefined,
    affectedComputers: num(body.affected_computers),
    reasons: errors.map((e) => e.reason),
    errors,
    isTimeout: apiErr?.code === 'ECONNABORTED',
    isNetworkError: apiErr?.code === 'ERR_NETWORK',
  };
}

// ── Shared draft revision fence & pending-apply confirmation helpers ─────────

export interface PendingApplyTarget {
  revision: number;
  savedAtSeq: number;
}

/** Record the revision active when a group starts editing (keeps the first revision until cleared or rebased). */
export function recordDraftBaseRevision<G extends string>(
  prev: Partial<Record<G, number>>,
  group: G,
  revision: number,
): Partial<Record<G, number>> {
  return prev[group] === undefined ? { ...prev, [group]: revision } : prev;
}

/** True when a group's draft started on an older revision than the latest server snapshot. */
export function isDraftRevisionStale<G extends string>(
  draftBaseRevisions: Partial<Record<G, number>>,
  group: G,
  currentRevision: number,
): boolean {
  const baseRev = draftBaseRevisions[group];
  return baseRev !== undefined && baseRev !== currentRevision;
}

/** Resolve the `expected_revision` for save/reset, fenced by the draft's opening revision. */
export function resolveExpectedRevision<G extends string>(
  draftBaseRevisions: Partial<Record<G, number>>,
  group: G | null,
  currentRevision: number,
): number {
  return group === null ? currentRevision : (draftBaseRevisions[group] ?? currentRevision);
}

/** Remove draft base revision entries for saved or discarded groups. */
export function clearDraftBaseRevisions<G extends string>(
  prev: Partial<Record<G, number>>,
  groups: Iterable<G>,
): Partial<Record<G, number>> {
  let changed = false;
  const next = { ...prev };
  for (const grp of groups) {
    if (grp in next) {
      delete next[grp];
      changed = true;
    }
  }
  return changed ? next : prev;
}

/** Track the highest written revision and the snapshot sequence active at save time. */
export function mergePendingApplyTarget(
  prev: PendingApplyTarget | null,
  revision: number,
  savedAtSeq: number,
): PendingApplyTarget {
  return {
    revision: prev === null ? revision : Math.max(prev.revision, revision),
    savedAtSeq,
  };
}

/** True once a post-save GET snapshot confirms all workers applied at least `target.revision`. */
export function isPendingApplyConfirmed(
  target: PendingApplyTarget | null,
  snapshot: Pick<DeploymentSettingsResponse, 'applied_revision' | 'pending_apply'> | undefined,
  snapshotSeq: number,
  isError: boolean,
): boolean {
  if (target === null || !snapshot || isError || snapshotSeq <= target.savedAtSeq) {
    return false;
  }
  return (
    typeof snapshot.applied_revision === 'number' &&
    snapshot.applied_revision >= target.revision &&
    snapshot.pending_apply === false
  );
}

/** True while either the server snapshot or a local post-save target is still syncing across workers. */
export function isPendingApplyActive(
  target: PendingApplyTarget | null,
  snapshot: Pick<DeploymentSettingsResponse, 'revision' | 'applied_revision' | 'pending_apply'>,
  snapshotSeq: number,
  hasRefreshError: boolean,
): boolean {
  const serverPending =
    Boolean(snapshot.pending_apply) ||
    (typeof snapshot.applied_revision === 'number' &&
      snapshot.applied_revision < snapshot.revision);
  const localPending =
    target !== null &&
    (hasRefreshError ||
      snapshotSeq <= target.savedAtSeq ||
      typeof snapshot.applied_revision !== 'number' ||
      snapshot.applied_revision < target.revision ||
      snapshot.pending_apply !== false);
  return serverPending || localPending;
}

/** Refresh the latest deployment settings after a 409 conflict while keeping local drafts intact for discard/rebase. */
export function refreshAfterRevisionConflict(opts: {
  clearNotice: () => void;
  refetch: () => unknown;
  onBeforeRefetch?: () => void;
}): void {
  opts.clearNotice();
  opts.onBeforeRefetch?.();
  void opts.refetch();
}

// ── Research Data Source External Access ─────────────────────────────────────

export interface ResearchSourceAccessItem {
  source_id: string;
  server_name: string;
  label_zh: string;
  label_en: string;
  description_zh: string;
  description_en: string;
  default_external_readable: boolean;
  external_readable: boolean;
  overridden: boolean;
  enabled: boolean;
  is_extra_plugin: boolean;
  prefixes: string[];
}

export interface ResearchSourceAccessResponse {
  revision: number;
  encryption_configured: boolean;
  sources: ResearchSourceAccessItem[];
}

export interface ResearchSourceAccessUpdatePayload {
  expected_revision?: number | null;
  overrides: Record<string, boolean | null>;
}

export interface ResearchSourceAccessUpdateResponse {
  revision: number;
  changed: string[];
  sources: ResearchSourceAccessItem[];
}

export const RESEARCH_SOURCE_ACCESS_ENDPOINT = `${DEPLOYMENT_SETTINGS_ENDPOINT}/research-sources`;

export async function fetchResearchSourceAccess(): Promise<ResearchSourceAccessResponse> {
  const { data } = await api.get<ResearchSourceAccessResponse>(RESEARCH_SOURCE_ACCESS_ENDPOINT);
  return data;
}

export async function updateResearchSourceAccess(
  payload: ResearchSourceAccessUpdatePayload,
): Promise<ResearchSourceAccessUpdateResponse> {
  const { data } = await api.put<ResearchSourceAccessUpdateResponse>(
    RESEARCH_SOURCE_ACCESS_ENDPOINT,
    payload,
  );
  return data;
}

// ── Connector Per-User Daily Quotas ──────────────────────────────────────────

export interface ConnectorDailyQuotaItem {
  connector_id: string;
  label_zh: string;
  label_en: string;
  required_capabilities: string[];
  require_all_capabilities: boolean;
  default_internal: number | null;
  default_external: number | null;
  override_internal: number | null;
  override_external: number | null;
  effective_internal: number | null;
  effective_external: number | null;
}

export interface ConnectorDailyQuotasResponse {
  revision: number;
  encryption_configured: boolean;
  connectors: ConnectorDailyQuotaItem[];
}

export interface ConnectorDailyQuotaOverrideUpdate {
  internal?: number | null;
  external?: number | null;
}

export interface ConnectorDailyQuotasUpdatePayload {
  expected_revision?: number | null;
  overrides: Record<string, ConnectorDailyQuotaOverrideUpdate>;
}

export interface ConnectorDailyQuotasUpdateResponse {
  revision: number;
  changed: string[];
  connectors: ConnectorDailyQuotaItem[];
}

export const CONNECTOR_DAILY_QUOTAS_ENDPOINT = `${DEPLOYMENT_SETTINGS_ENDPOINT}/connector-daily-quotas`;

export async function fetchConnectorDailyQuotas(): Promise<ConnectorDailyQuotasResponse> {
  const { data } = await api.get<ConnectorDailyQuotasResponse>(CONNECTOR_DAILY_QUOTAS_ENDPOINT);
  return data;
}

export async function updateConnectorDailyQuotas(
  payload: ConnectorDailyQuotasUpdatePayload,
): Promise<ConnectorDailyQuotasUpdateResponse> {
  const { data } = await api.put<ConnectorDailyQuotasUpdateResponse>(
    CONNECTOR_DAILY_QUOTAS_ENDPOINT,
    payload,
  );
  return data;
}
