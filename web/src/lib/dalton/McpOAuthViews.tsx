import React, { Suspense, useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, Copy, KeyRound, Plus, ShieldCheck, Trash2, Unlink } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useLocation } from 'react-router';
import { api } from '@/api/client';
import { BrandMark } from '@/components/brand/BrandMark';
import {
  DaltonActionConfirmButton,
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import PageLoading from '@/components/PageLoading/PageLoading';
import { Button } from '@/components/ui/button';
import { CheckboxChoice } from '@/components/ui/choice';
import { Select } from '@/components/ui/select';
import { useAuth } from '@/contexts/AuthContext';
import { copyText } from '@/lib/clipboard';
import { formatTimestamp } from '@/lib/format';
import '@/pages/Login/AuthPage.css';
import '@/pages/Login/LoginPage.css';

const LoginPage = React.lazy(() => import('@/pages/Login/LoginPage'));

const MCP_GRANTS_QUERY_KEY = ['dalton', 'mcp-grants'] as const;
const MCP_PATS_QUERY_KEY = ['dalton', 'mcp-pats'] as const;
const PAT_RESOURCE_SCOPES = [
  'agent:read',
  'data:read',
  'agent:run',
  'workspace:write',
  'automation:write',
] as const;
const DEFAULT_PAT_SCOPES = ['agent:read', 'data:read'] as const;
const RESOURCE_SCOPES = new Set<string>(PAT_RESOURCE_SCOPES);

type McpPatExpiryChoice = '30' | '90' | 'never';

export interface McpPatRecord {
  id: string;
  name: string;
  token_prefix: string;
  scopes: string[];
  created_at: string | null;
  last_used_at: string | null;
  expires_at: string | null;
}

export interface McpPatCreateResponse extends McpPatRecord {
  token: string;
}

interface McpPatsListResponse {
  pats: McpPatRecord[];
}

interface McpConsentScope {
  scope: string;
  label: string;
  description: string;
}

interface McpConsentDetails {
  req_id: string;
  client_id: string;
  client_name: string;
  client_name_self_asserted?: boolean;
  client_uri?: string | null;
  logo_uri?: string | null;
  registration_source: string;
  redirect_uri_origin?: string;
  resource: string;
  scopes: McpConsentScope[];
  user: {
    user_id: string;
    email?: string | null;
    tier: string;
  };
}

interface McpConsentDecisionResponse {
  redirect_url: string;
}

export interface McpGrantRecord {
  grant_id: string;
  client_id: string;
  client_name: string;
  scopes: string[];
  created_at: string | null;
  last_used_at: string | null;
}

interface McpGrantsListResponse {
  grants: McpGrantRecord[];
}

const TIER_LABEL_KEYS: Record<string, string> = {
  admin: 'daltonIntegrations:mcpConsent.tierAdmin',
  internal: 'daltonIntegrations:mcpConsent.tierInternal',
  external: 'daltonIntegrations:mcpConsent.tierExternal',
};

const CONSENT_SCOPE_DESC_KEYS: Record<string, { descKey: string }> = {
  'agent:read': { descKey: 'daltonIntegrations:mcpConsent.scopeDescAgentRead' },
  'data:read': { descKey: 'daltonIntegrations:mcpConsent.scopeDescDataRead' },
  'agent:run': { descKey: 'daltonIntegrations:mcpConsent.scopeDescAgentRun' },
  'workspace:write': { descKey: 'daltonIntegrations:mcpConsent.scopeDescWorkspaceWrite' },
  'automation:write': { descKey: 'daltonIntegrations:mcpConsent.scopeDescAutomationWrite' },
  offline_access: { descKey: 'daltonIntegrations:mcpConsent.scopeDescOfflineAccess' },
};

// The app shell locks body scrolling, so the consent page scrolls itself; the
// card's auto margin keeps it centred when short and reachable when tall.
const CONSENT_PAGE_SCROLL_STYLE: React.CSSProperties = {
  height: '100dvh',
  overflowY: 'auto',
  alignItems: 'flex-start',
};

function parseApiErrorMeta(err: unknown): { status?: number; code?: string } {
  if (!err || typeof err !== 'object') return {};
  const errObj = err as {
    status?: unknown;
    code?: unknown;
    response?: {
      status?: unknown;
      data?: {
        code?: unknown;
        error?: unknown;
        type?: unknown;
        detail?: unknown;
      };
    };
  };
  const status =
    typeof errObj.response?.status === 'number'
      ? errObj.response.status
      : typeof errObj.status === 'number'
        ? errObj.status
        : undefined;
  const data = errObj.response?.data;
  const detail = data?.detail;
  const detailObj =
    detail && typeof detail === 'object'
      ? (detail as { code?: unknown; type?: unknown; error?: unknown })
      : null;
  const rawCode =
    detailObj?.code ??
    detailObj?.type ??
    detailObj?.error ??
    data?.code ??
    data?.error ??
    data?.type ??
    errObj.code;
  const code = typeof rawCode === 'string' && rawCode.trim() ? rawCode.trim() : undefined;
  return { status, code };
}

function resolveApiErrorMessage(
  err: unknown,
  fallback: string,
  options?: {
    byCode?: Record<string, string>;
    byStatus?: Record<number, string>;
  },
): string {
  const { status, code } = parseApiErrorMeta(err);
  if (code && options?.byCode?.[code]) {
    return options.byCode[code];
  }
  if (typeof status === 'number' && options?.byStatus?.[status]) {
    return options.byStatus[status];
  }
  return fallback;
}

function isSafeRedirectUrl(raw: string): boolean {
  try {
    const url = new URL(raw);
    if (url.username || url.password || url.hash) return false;
    if (url.protocol === 'https:') {
      return url.hostname !== 'localhost' && !url.hostname.endsWith('.localhost');
    }
    const normalizedHost = url.hostname.replace(/^\[|\]$/g, '');
    if (url.protocol === 'http:' && (normalizedHost === '127.0.0.1' || normalizedHost === '::1')) {
      return true;
    }
    return false;
  } catch {
    return false;
  }
}

async function probeMcpGatewayEnabled(): Promise<boolean> {
  try {
    const { status, data } = await api.get<{ resource?: string }>(
      '/.well-known/oauth-protected-resource/mcp',
    );
    return status === 200 && typeof data?.resource === 'string' && data.resource.startsWith('https://');
  } catch {
    return false;
  }
}

/**
 * OAuth 2.1 consent page (`/oauth/mcp/consent?req_id=...`).
 *
 * - Probes whether the MCP gateway is enabled first; when disabled, renders "未找到"
 *   immediately without showing the login page.
 * - When enabled and unauthenticated, renders `<LoginPage />` inline so signing in
 *   flips `isLoggedIn` in-place without losing `?req_id=...`.
 * - Displays callback scheme/host/port, CIMD client_id URL, self-asserted notice for
 *   DCR client names, and per-scope checkboxes passed as `approved_scopes`.
 */
export function OAuthMcpConsentPage() {
  const { t } = useTranslation();
  const { search } = useLocation();
  const { isInitialized, isLoggedIn } = useAuth();
  const [submitting, setSubmitting] = useState<'approve' | 'deny' | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [selectedScopes, setSelectedScopes] = useState<string[] | null>(null);

  const reqId = new URLSearchParams(search).get('req_id')?.trim() ?? '';

  const gatewayProbe = useQuery<boolean>({
    queryKey: ['dalton', 'mcp-gateway-enabled-probe'],
    queryFn: probeMcpGatewayEnabled,
    staleTime: 60_000,
    retry: false,
  });

  const gatewayEnabled = gatewayProbe.data === true;

  const consentQuery = useQuery<McpConsentDetails>({
    queryKey: ['dalton', 'mcp-consent', reqId],
    queryFn: async () => {
      const { data } = await api.get<McpConsentDetails>(
        `/api/v1/oauth/mcp/consent/${encodeURIComponent(reqId)}`,
      );
      return data;
    },
    enabled: gatewayEnabled && isInitialized && isLoggedIn && Boolean(reqId),
    retry: false,
  });

  const details = consentQuery.data;
  const initializedReqIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (details && initializedReqIdRef.current !== details.req_id) {
      initializedReqIdRef.current = details.req_id;
      setSelectedScopes(details.scopes.map((s) => s.scope));
    }
  }, [details]);

  if (gatewayProbe.isPending) {
    return <PageLoading />;
  }

  if (!gatewayEnabled) {
    return (
      <div className="login-page owns-its-edge" style={CONSENT_PAGE_SCROLL_STYLE}>
        <div className="login-page__card" style={{ maxWidth: '420px', width: '100%', margin: 'auto' }}>
          <div className="login-page__card-header">
            <BrandMark className="login-page__logo-icon" />
            <h1 className="login-page__title">{t('daltonIntegrations:mcpConsent.notFoundTitle')}</h1>
          </div>
          <p className="login-page__subtitle">{t('daltonIntegrations:mcpConsent.notFoundDescription')}</p>
        </div>
      </div>
    );
  }

  if (!isInitialized) {
    return <PageLoading />;
  }

  if (!isLoggedIn) {
    return (
      <Suspense fallback={<PageLoading />}>
        <LoginPage />
      </Suspense>
    );
  }

  const effectiveSelected = selectedScopes ?? (details ? details.scopes.map((s) => s.scope) : []);
  const hasAnyResourceScope = effectiveSelected.some((s) => RESOURCE_SCOPES.has(s));

  const toggleScope = (scope: string) => {
    setSelectedScopes((prev) => {
      const current = prev ?? (details ? details.scopes.map((s) => s.scope) : []);
      if (current.includes(scope)) {
        return current.filter((item) => item !== scope);
      }
      return [...current, scope];
    });
  };

  const handleDecision = async (decision: 'approve' | 'deny') => {
    if (!reqId || submitting) return;
    if (decision === 'approve' && !hasAnyResourceScope) {
      setSubmitError(t('daltonIntegrations:mcpConsent.scopeRequired'));
      return;
    }
    setSubmitError(null);
    setSubmitting(decision);
    try {
      const payload =
        decision === 'approve'
          ? { decision, approved_scopes: effectiveSelected }
          : { decision };
      const { data } = await api.post<McpConsentDecisionResponse>(
        `/api/v1/oauth/mcp/consent/${encodeURIComponent(reqId)}`,
        payload,
      );
      if (!data?.redirect_url || !isSafeRedirectUrl(data.redirect_url)) {
        setSubmitError(t('daltonIntegrations:mcpConsent.invalidRedirectUri'));
        setSubmitting(null);
        return;
      }
      window.location.assign(data.redirect_url);
    } catch (err: unknown) {
      setSubmitError(
        resolveApiErrorMessage(err, t('settings:dalton.mcpConsent.submitError'), {
          byCode: {
            account_suspended: t('settings:dalton.mcpConsent.accountStatusRequired'),
          },
          byStatus: {
            401: t('settings:dalton.mcpConsent.authRequired'),
            403: t('settings:dalton.mcpConsent.permissionRequired'),
            404: t('settings:dalton.mcpConsent.requestExpired'),
            409: t('settings:dalton.mcpConsent.requestHandled'),
            503: t('settings:dalton.mcpConsent.serviceUnavailable'),
          },
        }),
      );
      setSubmitting(null);
    }
  };

  const isCimd = details?.registration_source === 'cimd';
  const isBuiltin = details?.registration_source === 'builtin';
  const isSelfAssertedName = details?.client_name_self_asserted ?? (!isCimd && !isBuiltin);

  return (
    <div className="login-page owns-its-edge" style={CONSENT_PAGE_SCROLL_STYLE}>
      <div className="login-page__card" style={{ maxWidth: '500px', width: '100%', margin: 'auto' }}>
        <div className="login-page__card-header">
          <BrandMark className="login-page__logo-icon" />
          <h1 className="login-page__title">{t('daltonIntegrations:mcpConsent.pageTitle')}</h1>
        </div>

        {!reqId && (
          <div className="login-page__form">
            <div className="login-page__error" role="alert">
              {t('daltonIntegrations:mcpConsent.missingReqId')}
            </div>
          </div>
        )}

        {reqId && consentQuery.isPending && (
          <p className="login-page__subtitle">{t('daltonIntegrations:mcpConsent.loadingDetails')}</p>
        )}

        {reqId && consentQuery.isError && (
          <div className="login-page__form">
            <div className="login-page__error" role="alert">
              {resolveApiErrorMessage(
                consentQuery.error,
                t('settings:dalton.mcpConsent.requestExpired'),
                {
                  byCode: {
                    account_suspended: t('settings:dalton.mcpConsent.accountStatusRequired'),
                  },
                  byStatus: {
                    401: t('settings:dalton.mcpConsent.signInRequired'),
                    403: t('settings:dalton.mcpConsent.permissionRequired'),
                    404: t('settings:dalton.mcpConsent.requestExpired'),
                    410: t('settings:dalton.mcpConsent.requestExpired'),
                    503: t('settings:dalton.mcpConsent.serviceUnavailable'),
                  },
                },
              )}
            </div>
          </div>
        )}

        {details && (
          <div className="space-y-4 text-left">
            <div
              className="rounded-lg border p-3.5 space-y-2"
              style={{
                borderColor: 'var(--color-border-default)',
                backgroundColor: 'var(--color-bg-subtle)',
              }}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('daltonIntegrations:mcpConsent.clientHeading')}
                </span>
                <DaltonStatusBadge
                  tone={isBuiltin ? 'neutral' : isCimd ? 'accent' : 'warning'}
                  label={
                    isBuiltin
                      ? t('daltonIntegrations:mcpConsent.badgeBuiltin')
                      : isCimd
                        ? t('daltonIntegrations:mcpConsent.badgeCimd')
                        : t('daltonIntegrations:mcpConsent.badgeDcr')
                  }
                />
              </div>
              <div className="text-base font-semibold" style={{ color: 'var(--color-text-primary)' }}>
                {isBuiltin
                  ? t('daltonIntegrations:mcpConsent.builtinClientName')
                  : details.client_name}
              </div>
              {isSelfAssertedName && (
                <p className="text-xs" style={{ color: 'var(--color-warning)' }}>
                  {t('daltonIntegrations:mcpConsent.selfAssertedWarning')}
                </p>
              )}
              {isCimd && (
                <div className="space-y-0.5">
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('daltonIntegrations:mcpConsent.clientMetadataUrl')}
                  </div>
                  <div
                    className="text-xs break-all font-mono"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {details.client_id}
                  </div>
                </div>
              )}
              {details.redirect_uri_origin && (
                <div className="space-y-0.5 pt-1 border-t" style={{ borderColor: 'var(--color-border-muted)' }}>
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('daltonIntegrations:mcpConsent.redirectOriginLabel')}
                  </div>
                  <div
                    className="text-xs break-all font-mono font-medium"
                    style={{ color: 'var(--color-text-primary)' }}
                  >
                    {details.redirect_uri_origin}
                  </div>
                </div>
              )}
            </div>

            <div
              className="rounded-lg border p-3.5 space-y-1"
              style={{ borderColor: 'var(--color-border-default)' }}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('daltonIntegrations:mcpConsent.accountHeading')}
                </span>
                <DaltonStatusBadge
                  tone="neutral"
                  label={
                    TIER_LABEL_KEYS[details.user.tier]
                      ? t(TIER_LABEL_KEYS[details.user.tier])
                      : details.user.tier
                  }
                />
              </div>
              <div className="text-sm font-medium" style={{ color: 'var(--color-text-primary)' }}>
                {details.user.email || details.user.user_id}
              </div>
              {details.user.tier === 'external' && (
                <p className="text-xs pt-1" style={{ color: 'var(--color-text-secondary)' }}>
                  {t('daltonIntegrations:mcpConsent.externalAccountNote')}
                </p>
              )}
            </div>

            <div className="space-y-2">
              <div
                className="flex items-center gap-1.5 text-xs font-medium"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                <ShieldCheck className="h-4 w-4" />
                <span>
                  {t('daltonIntegrations:mcpConsent.scopesHeading', {
                    selected: effectiveSelected.length,
                    total: details.scopes.length,
                  })}
                </span>
              </div>
              <ul
                className="rounded-lg border divide-y"
                style={{ borderColor: 'var(--color-border-default)' }}
              >
                {details.scopes.map((item) => {
                  const checked = effectiveSelected.includes(item.scope);
                  const scopeLabelKey = GRANT_SCOPE_I18N_KEYS[item.scope];
                  const scopeDescEntry = CONSENT_SCOPE_DESC_KEYS[item.scope];
                  const scopeLabel = scopeLabelKey ? t(scopeLabelKey) : item.label;
                  const scopeDescription = scopeDescEntry ? t(scopeDescEntry.descKey) : item.description;
                  return (
                    <li key={item.scope} className="px-3.5 py-2.5">
                      <CheckboxChoice
                        checked={checked}
                        onCheckedChange={() => toggleScope(item.scope)}
                        size="md"
                        className="items-start gap-2.5"
                        markClassName="mt-0.5"
                      >
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex items-center justify-between gap-2">
                            <span
                              className="text-sm font-medium"
                              style={{ color: 'var(--color-text-primary)' }}
                            >
                              {scopeLabel}
                            </span>
                            <code
                              className="text-[11px] px-1.5 py-0.5 rounded"
                              style={{
                                color: 'var(--color-text-tertiary)',
                                backgroundColor: 'var(--color-bg-subtle)',
                              }}
                            >
                              {item.scope}
                            </code>
                          </div>
                          {scopeDescription && (
                            <p className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                              {scopeDescription}
                            </p>
                          )}
                        </div>
                      </CheckboxChoice>
                    </li>
                  );
                })}
              </ul>
            </div>

            {!hasAnyResourceScope && (
              <DaltonInlineNotice tone="warning">
                {t('daltonIntegrations:mcpConsent.scopeRequiredNotice')}
              </DaltonInlineNotice>
            )}

            {submitError && (
              <DaltonInlineNotice tone="error">{submitError}</DaltonInlineNotice>
            )}

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button
                type="button"
                variant="outline"
                disabled={submitting !== null}
                onClick={() => void handleDecision('deny')}
              >
                {submitting === 'deny'
                  ? t('daltonIntegrations:mcpConsent.denying')
                  : t('daltonIntegrations:mcpConsent.deny')}
              </Button>
              <Button
                type="button"
                disabled={submitting !== null || !hasAnyResourceScope}
                onClick={() => void handleDecision('approve')}
              >
                {submitting === 'approve'
                  ? t('daltonIntegrations:mcpConsent.approving')
                  : t('daltonIntegrations:mcpConsent.approve')}
              </Button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * Settings → Integrations card listing active remote MCP OAuth grants with instant disconnect.
 */
export function DaltonMcpGrantsCard() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const [notice, setNotice] = useState<{ tone: 'success' | 'error'; text: string } | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);

  const grantsQuery = useQuery<McpGrantsListResponse>({
    queryKey: MCP_GRANTS_QUERY_KEY,
    queryFn: async () => {
      const { data } = await api.get<McpGrantsListResponse>('/api/v1/dalton/integrations/mcp-grants');
      return data;
    },
    staleTime: 30_000,
  });

  const revokeMutation = useMutation({
    mutationFn: async (grantId: string) => {
      setRevokingId(grantId);
      await api.delete(`/api/v1/dalton/integrations/mcp-grants/${encodeURIComponent(grantId)}`);
    },
    onSuccess: () => {
      setNotice({ tone: 'success', text: t('settings:dalton.mcpGrants.revokedNotice') });
      void queryClient.invalidateQueries({ queryKey: MCP_GRANTS_QUERY_KEY });
    },
    onError: (err: unknown) => {
      setNotice({
        tone: 'error',
        text: resolveApiErrorMessage(err, t('settings:dalton.mcpGrants.revokeError'), {
          byCode: {
            account_suspended: t('settings:dalton.mcpGrants.accountStatusRequired'),
          },
          byStatus: {
            401: t('settings:dalton.mcpGrants.authRequired'),
            403: t('settings:dalton.mcpGrants.permissionRequired'),
            404: t('settings:dalton.mcpGrants.revokeNotFound'),
            503: t('settings:dalton.mcpGrants.serviceUnavailable'),
          },
        }),
      });
    },
    onSettled: () => {
      setRevokingId(null);
    },
  });

  const grants = grantsQuery.data?.grants ?? [];

  return (
    <DaltonSettingsCard
      id="dalton-mcp-grants"
      testId="dalton-mcp-grants-card"
      title={t('settings:dalton.mcpGrants.title')}
      description={t('settings:dalton.mcpGrants.description')}
      layout="rows"
      action={
        <DaltonRefreshButton
          busy={grantsQuery.isFetching}
          onClick={() => void grantsQuery.refetch()}
        />
      }
      below={notice ? <DaltonInlineNotice tone={notice.tone}>{notice.text}</DaltonInlineNotice> : undefined}
    >
      {grantsQuery.isPending && (
        <DaltonLoadingRow label={t('settings:dalton.mcpGrants.loading')} />
      )}

      {grantsQuery.isError && (
        <div className="px-4 py-3">
          <DaltonInlineNotice tone="error">
            {resolveApiErrorMessage(grantsQuery.error, t('settings:dalton.mcpGrants.loadError'), {
              byCode: {
                account_suspended: t('settings:dalton.mcpGrants.accountStatusRequired'),
              },
              byStatus: {
                401: t('settings:dalton.mcpGrants.loadAuthRequired'),
                403: t('settings:dalton.mcpGrants.permissionRequired'),
                503: t('settings:dalton.mcpGrants.loadServiceUnavailable'),
              },
            })}
          </DaltonInlineNotice>
        </div>
      )}

      {!grantsQuery.isPending && !grantsQuery.isError && grants.length === 0 && (
        <div
          className="px-[18px] py-3.5 text-xs"
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          {t('settings:dalton.mcpGrants.empty')}
        </div>
      )}

      {grants.map((grant) => {
        const scopeSummary = grant.scopes
          .map((s) => (GRANT_SCOPE_I18N_KEYS[s] ? t(GRANT_SCOPE_I18N_KEYS[s]) : s))
          .join(' · ');
        const meta = t('settings:dalton.mcpGrants.metaLine', {
          created: formatTimestamp(grant.created_at, i18n.language) || '—',
          lastUsed:
            formatTimestamp(grant.last_used_at, i18n.language) ||
            t('settings:dalton.mcpGrants.awaitingFirstUse'),
        });
        const busy = revokingId === grant.grant_id;
        return (
          <DaltonItemRow
            key={grant.grant_id}
            testId={`mcp-grant-row-${grant.grant_id}`}
            title={
              <>
                <span>{grant.client_name}</span>
                <DaltonStatusBadge
                  tone="success"
                  label={t('settings:dalton.mcpGrants.statusConnected')}
                />
              </>
            }
            subtitle={scopeSummary || grant.scopes.join(', ')}
            meta={meta}
            trailing={
              <DaltonActionConfirmButton
                label={
                  busy
                    ? t('settings:dalton.mcpGrants.revoking')
                    : t('settings:dalton.mcpGrants.revoke')
                }
                confirmTitle={t('settings:dalton.mcpGrants.revokeConfirmTitle')}
                confirmMessage={t('settings:dalton.mcpGrants.revokeConfirmMessage', {
                  name: grant.client_name,
                })}
                confirmLabel={t('settings:dalton.mcpGrants.revokeConfirmAction')}
                icon={<Unlink className="h-3.5 w-3.5" />}
                busy={busy}
                onConfirm={() => revokeMutation.mutate(grant.grant_id)}
                className="h-8 gap-1.5 text-xs tap-target"
                testId={`mcp-grant-revoke-${grant.grant_id}`}
              />
            }
          />
        );
      })}
    </DaltonSettingsCard>
  );
}

const PAT_SCOPE_I18N_KEYS: Record<string, string> = {
  'agent:read': 'settings:dalton.mcpPats.scopeAgentRead',
  'data:read': 'settings:dalton.mcpPats.scopeDataRead',
  'agent:run': 'settings:dalton.mcpPats.scopeAgentRun',
  'workspace:write': 'settings:dalton.mcpPats.scopeWorkspaceWrite',
  'automation:write': 'settings:dalton.mcpPats.scopeAutomationWrite',
};

const GRANT_SCOPE_I18N_KEYS: Record<string, string> = {
  ...PAT_SCOPE_I18N_KEYS,
  offline_access: 'settings:dalton.mcpGrants.scopeOfflineAccess',
};

function isPatExpired(expiresAt: string | null): boolean {
  if (!expiresAt) return false;
  const parsed = Date.parse(expiresAt);
  return Number.isFinite(parsed) && parsed <= Date.now();
}

/**
 * Settings → Integrations card for generating, viewing, and revoking MCP Personal Access Tokens.
 */
export function DaltonMcpPatsCard() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const [formOpen, setFormOpen] = useState(false);
  const [name, setName] = useState('');
  const [selectedScopes, setSelectedScopes] = useState<string[]>([...DEFAULT_PAT_SCOPES]);
  const [expiry, setExpiry] = useState<McpPatExpiryChoice>('30');
  const [formError, setFormError] = useState<string | null>(null);
  const [createdPat, setCreatedPat] = useState<{ id: string; token: string } | null>(null);
  const [copied, setCopied] = useState(false);
  const [notice, setNotice] = useState<{ tone: 'success' | 'error'; text: string } | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const patsQuery = useQuery<McpPatsListResponse>({
    queryKey: MCP_PATS_QUERY_KEY,
    queryFn: async () => {
      const { data } = await api.get<McpPatsListResponse>('/api/v1/oauth/mcp/pats');
      return data;
    },
    staleTime: 30_000,
  });

  const resetCreateForm = () => {
    setName('');
    setSelectedScopes([...DEFAULT_PAT_SCOPES]);
    setExpiry('30');
    setFormError(null);
  };

  const createMutation = useMutation({
    mutationFn: async (payload: {
      name: string;
      scopes: string[];
      expires_in_days: 30 | 90 | null;
    }): Promise<McpPatRecord> => {
      const { data } = await api.post<McpPatCreateResponse>('/api/v1/oauth/mcp/pats', payload);
      const { token, ...metadata } = data;
      if (mountedRef.current) {
        setCreatedPat({ id: metadata.id, token });
      }
      return metadata;
    },
    onSuccess: () => {
      setCopied(false);
      setFormOpen(false);
      resetCreateForm();
      setNotice(null);
      void queryClient.invalidateQueries({ queryKey: MCP_PATS_QUERY_KEY });
    },
    onError: (err: unknown) => {
      setFormError(
        resolveApiErrorMessage(err, t('settings:dalton.mcpPats.createError'), {
          byCode: {
            account_suspended: t('settings:dalton.mcpPats.accountStatusRequired'),
          },
          byStatus: {
            400: t('settings:dalton.mcpPats.createInvalidInput'),
            401: t('settings:dalton.mcpPats.authRequired'),
            403: t('settings:dalton.mcpPats.permissionRequired'),
            422: t('settings:dalton.mcpPats.createInvalidInput'),
            503: t('settings:dalton.mcpPats.serviceUnavailable'),
          },
        }),
      );
    },
  });

  const revokeMutation = useMutation({
    mutationFn: async (patId: string) => {
      setRevokingId(patId);
      await api.delete(`/api/v1/oauth/mcp/pats/${encodeURIComponent(patId)}`);
      return patId;
    },
    onSuccess: (patId) => {
      setCreatedPat((prev) => (prev?.id === patId ? null : prev));
      setNotice({ tone: 'success', text: t('settings:dalton.mcpPats.revokedNotice') });
      void queryClient.invalidateQueries({ queryKey: MCP_PATS_QUERY_KEY });
    },
    onError: (err: unknown) => {
      setNotice({
        tone: 'error',
        text: resolveApiErrorMessage(err, t('settings:dalton.mcpPats.revokeError'), {
          byCode: {
            account_suspended: t('settings:dalton.mcpPats.accountStatusRequired'),
          },
          byStatus: {
            401: t('settings:dalton.mcpPats.authRequired'),
            403: t('settings:dalton.mcpPats.permissionRequired'),
            404: t('settings:dalton.mcpPats.revokeNotFound'),
            503: t('settings:dalton.mcpPats.serviceUnavailable'),
          },
        }),
      });
    },
    onSettled: () => {
      setRevokingId(null);
    },
  });

  const toggleScope = (scope: string) => {
    setSelectedScopes((prev) =>
      prev.includes(scope) ? prev.filter((item) => item !== scope) : [...prev, scope],
    );
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setFormError(t('settings:dalton.mcpPats.nameRequired'));
      return;
    }
    if (selectedScopes.length === 0) {
      setFormError(t('settings:dalton.mcpPats.scopeRequired'));
      return;
    }
    setFormError(null);
    const expires_in_days = expiry === 'never' ? null : (Number(expiry) as 30 | 90);
    createMutation.mutate({
      name: trimmed,
      scopes: selectedScopes,
      expires_in_days,
    });
  };

  const handleCopyToken = async () => {
    if (!createdPat?.token) return;
    try {
      await copyText(createdPat.token);
      setCopied(true);
    } catch {
      setNotice({ tone: 'error', text: t('settings:dalton.mcpPats.copyFailed') });
    }
  };

  const pats = patsQuery.data?.pats ?? [];

  return (
    <DaltonSettingsCard
      id="dalton-mcp-pats"
      testId="dalton-mcp-pats-card"
      title={t('settings:dalton.mcpPats.title')}
      description={t('settings:dalton.mcpPats.description')}
      layout="rows"
      action={
        <div className="flex items-center gap-2">
          <DaltonRefreshButton
            busy={patsQuery.isFetching}
            onClick={() => void patsQuery.refetch()}
          />
          <Button
            type="button"
            variant={formOpen ? 'outline' : 'default'}
            size="sm"
            className="h-8 gap-1.5 text-xs"
            onClick={() => {
              if (formOpen) {
                setFormOpen(false);
                resetCreateForm();
              } else {
                resetCreateForm();
                setFormOpen(true);
              }
            }}
          >
            {!formOpen && <Plus className="h-3.5 w-3.5" />}
            <span>
              {formOpen
                ? t('settings:dalton.mcpPats.cancel')
                : t('settings:dalton.mcpPats.newToken')}
            </span>
          </Button>
        </div>
      }
      below={notice ? <DaltonInlineNotice tone={notice.tone}>{notice.text}</DaltonInlineNotice> : undefined}
    >
      {createdPat && (
        <div
          data-testid="mcp-pat-created-banner"
          className="px-[18px] py-3.5 space-y-2.5 border-b"
          style={{
            borderColor: 'var(--color-border-muted)',
            backgroundColor: 'var(--color-bg-subtle)',
          }}
        >
          <div className="flex items-center gap-2 text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
            <KeyRound className="h-4 w-4 shrink-0" />
            <span>{t('settings:dalton.mcpPats.createdNotice')}</span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <code
              data-testid="mcp-pat-plaintext-token"
              className="flex-1 min-w-0 break-all rounded border px-2.5 py-1.5 text-xs font-mono select-all"
              style={{
                borderColor: 'var(--color-border-default)',
                backgroundColor: 'var(--color-bg-card)',
                color: 'var(--color-text-primary)',
              }}
            >
              {createdPat.token}
            </code>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 gap-1.5 text-xs"
              onClick={() => void handleCopyToken()}
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              <span>
                {copied
                  ? t('settings:dalton.mcpPats.copied')
                  : t('settings:dalton.mcpPats.copyToken')}
              </span>
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-8 text-xs"
              onClick={() => {
                setCreatedPat(null);
                setCopied(false);
              }}
            >
              {t('settings:dalton.mcpPats.dismissToken')}
            </Button>
          </div>
        </div>
      )}

      {formOpen && (
        <form
          data-testid="mcp-pat-create-form"
          onSubmit={handleSubmit}
          className="px-[18px] py-4 space-y-3.5 border-b"
          style={{
            borderColor: 'var(--color-border-muted)',
            backgroundColor: 'var(--color-bg-subtle)',
          }}
        >
          <div className="space-y-1.5">
            <label
              htmlFor="mcp-pat-name"
              className="block text-xs font-medium"
              style={{ color: 'var(--color-text-secondary)' }}
            >
              {t('settings:dalton.mcpPats.nameLabel')}
            </label>
            <input
              id="mcp-pat-name"
              type="text"
              maxLength={120}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={t('settings:dalton.mcpPats.namePlaceholder')}
              className="w-full rounded-md border px-3 py-1.5 text-sm"
              style={{
                borderColor: 'var(--color-border-default)',
                backgroundColor: 'var(--color-bg-card)',
                color: 'var(--color-text-primary)',
              }}
            />
          </div>

          <div className="space-y-1.5">
            <div className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
              {t('settings:dalton.mcpPats.scopesLabel')}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              {PAT_RESOURCE_SCOPES.map((scope) => {
                const checked = selectedScopes.includes(scope);
                return (
                  <CheckboxChoice
                    key={scope}
                    checked={checked}
                    onCheckedChange={() => toggleScope(scope)}
                    size="sm"
                    className="items-center gap-2 rounded-md border px-2.5 py-2 text-xs"
                    style={{
                      borderColor: 'var(--color-border-default)',
                      backgroundColor: 'var(--color-bg-card)',
                      color: 'var(--color-text-primary)',
                    }}
                  >
                    <span className="min-w-0 flex-1 truncate">
                      {t(PAT_SCOPE_I18N_KEYS[scope] ?? scope)}
                    </span>
                    <code
                      className="text-[11px] px-1 py-0.5 rounded"
                      style={{
                        color: 'var(--color-text-tertiary)',
                        backgroundColor: 'var(--color-bg-subtle)',
                      }}
                    >
                      {scope}
                    </code>
                  </CheckboxChoice>
                );
              })}
            </div>
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="mcp-pat-expiry"
              className="block text-xs font-medium"
              style={{ color: 'var(--color-text-secondary)' }}
            >
              {t('settings:dalton.mcpPats.expiryLabel')}
            </label>
            <Select
              id="mcp-pat-expiry"
              value={expiry}
              onChange={(e) => setExpiry(e.target.value as McpPatExpiryChoice)}
              className="w-fit"
            >
              <option value="30">{t('settings:dalton.mcpPats.expiry30Days')}</option>
              <option value="90">{t('settings:dalton.mcpPats.expiry90Days')}</option>
              <option value="never">{t('settings:dalton.mcpPats.expiryNever')}</option>
            </Select>
          </div>

          {formError && <DaltonInlineNotice tone="error">{formError}</DaltonInlineNotice>}

          <div className="flex items-center justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 text-xs"
              disabled={createMutation.isPending}
              onClick={() => {
                setFormOpen(false);
                resetCreateForm();
              }}
            >
              {t('settings:dalton.mcpPats.cancel')}
            </Button>
            <Button
              type="submit"
              size="sm"
              className="h-8 text-xs"
              disabled={createMutation.isPending}
            >
              {createMutation.isPending
                ? t('settings:dalton.mcpPats.creating')
                : t('settings:dalton.mcpPats.createSubmit')}
            </Button>
          </div>
        </form>
      )}

      {patsQuery.isPending && <DaltonLoadingRow label={t('settings:dalton.mcpPats.loading')} />}

      {patsQuery.isError && (
        <div className="px-4 py-3">
          <DaltonInlineNotice tone="error">
            {resolveApiErrorMessage(patsQuery.error, t('settings:dalton.mcpPats.loadError'), {
              byCode: {
                account_suspended: t('settings:dalton.mcpPats.accountStatusRequired'),
              },
              byStatus: {
                401: t('settings:dalton.mcpPats.authRequired'),
                403: t('settings:dalton.mcpPats.permissionRequired'),
                503: t('settings:dalton.mcpPats.serviceUnavailable'),
              },
            })}
          </DaltonInlineNotice>
        </div>
      )}

      {!patsQuery.isPending && !patsQuery.isError && pats.length === 0 && (
        <div
          className="px-[18px] py-3.5 text-xs"
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          {t('settings:dalton.mcpPats.empty')}
        </div>
      )}

      {pats.map((pat) => {
        const expired = isPatExpired(pat.expires_at);
        const busy = revokingId === pat.id;
        const scopeSummary = pat.scopes
          .map((s) => (PAT_SCOPE_I18N_KEYS[s] ? t(PAT_SCOPE_I18N_KEYS[s]) : s))
          .join(' · ');
        const meta = t('settings:dalton.mcpPats.metaLine', {
          created: formatTimestamp(pat.created_at, i18n.language) || '—',
          lastUsed:
            formatTimestamp(pat.last_used_at, i18n.language) ||
            t('settings:dalton.mcpPats.awaitingFirstUse'),
          expires: pat.expires_at
            ? formatTimestamp(pat.expires_at, i18n.language) || '—'
            : t('settings:dalton.mcpPats.expiryNever'),
        });
        return (
          <DaltonItemRow
            key={pat.id}
            testId={`mcp-pat-row-${pat.id}`}
            title={
              <>
                <span>{pat.name}</span>
                <code
                  className="text-[11px] px-1.5 py-0.5 rounded font-mono"
                  style={{
                    color: 'var(--color-text-tertiary)',
                    backgroundColor: 'var(--color-bg-subtle)',
                  }}
                >
                  {pat.token_prefix}…
                </code>
                <DaltonStatusBadge
                  tone={expired ? 'warning' : 'success'}
                  label={
                    expired
                      ? t('settings:dalton.mcpPats.statusExpired')
                      : t('settings:dalton.mcpPats.statusActive')
                  }
                />
              </>
            }
            subtitle={scopeSummary || pat.scopes.join(', ')}
            meta={meta}
            trailing={
              <DaltonActionConfirmButton
                label={
                  busy
                    ? t('settings:dalton.mcpPats.revoking')
                    : t('settings:dalton.mcpPats.revoke')
                }
                confirmTitle={t('settings:dalton.mcpPats.revokeConfirmTitle')}
                confirmMessage={t('settings:dalton.mcpPats.revokeConfirmMessage', {
                  name: pat.name,
                })}
                confirmLabel={t('settings:dalton.mcpPats.revokeConfirmAction')}
                icon={<Trash2 className="h-3.5 w-3.5" />}
                busy={busy}
                onConfirm={() => revokeMutation.mutate(pat.id)}
                className="h-8 gap-1.5 text-xs"
                testId={`mcp-pat-revoke-${pat.id}`}
              />
            }
          />
        );
      })}
    </DaltonSettingsCard>
  );
}

export default OAuthMcpConsentPage;
