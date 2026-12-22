import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useLocation } from 'react-router';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Select } from '@/components/ui/select';
import {
  DaltonAdvancedFold,
  DaltonInlineNotice,
  DaltonSettingsCard,
  DaltonStatusBadge,
  type DaltonStatusTone,
} from '@/components/dalton/primitives';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useModels } from '@/hooks/useModels';
import {
  clearDraftBaseRevisions,
  fetchDeploymentSettings,
  isDraftRevisionStale,
  isPendingApplyActive,
  isPendingApplyConfirmed,
  mergePendingApplyTarget,
  parseDeploymentSettingsError,
  recordDraftBaseRevision,
  refreshAfterRevisionConflict,
  resolveExpectedRevision,
  updateDeploymentSettings,
  type CredentialSource,
  type DeploymentSettingField,
  type DeploymentSettingsResponse,
  type PendingApplyTarget,
} from '@/lib/dalton/deploymentCredentials';
import { DeploymentStaleDraftNotice } from '@/lib/dalton/DeploymentSettingsNotice';
import { indexCatalog } from '@/lib/providerCatalog';
import { queryKeys } from '@/lib/queryKeys';
import { useProviderStatus } from '../../hooks/useProviderStatus';
import { useTeamModelCatalog } from './useTeamModelCatalog';

const DALTON_DISABLED_PROVIDERS_KEY = 'DALTON_DISABLED_PROVIDERS';
const DALTON_ASSIST_FALLBACK_MODEL_KEY = 'DALTON_ASSIST_FALLBACK_MODEL';

type ModelPolicyKey = typeof DALTON_DISABLED_PROVIDERS_KEY | typeof DALTON_ASSIST_FALLBACK_MODEL_KEY;

const SOURCE_TONE: Record<CredentialSource, DaltonStatusTone> = {
  env: 'accent',
  saved: 'success',
  unset: 'neutral',
};

function parseCsvList(raw: string | null | undefined): string[] {
  if (!raw) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(',')) {
    const trimmed = part.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

function isOAuthIdentifier(value: string): boolean {
  return value.trim().toLowerCase().endsWith('-oauth');
}

function sourceBadgeLabel(
  source: CredentialSource,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string {
  if (source === 'env') return t('settings:dalton.deploymentCredentials.sourceEnv');
  if (source === 'saved') return t('settings:dalton.deploymentCredentials.sourceSaved');
  return t('settings:dalton.deploymentCredentials.sourceUnset');
}

/**
 * Team-level advanced model routing policies (globally disabled providers & assist task fallback models).
 * Backed by the existing deployment-settings API (`DALTON_DISABLED_PROVIDERS`, `DALTON_ASSIST_FALLBACK_MODEL`).
 */
export function TeamModelAdvancedCard() {
  const { t, i18n } = useTranslation();
  const isZh = (i18n.resolvedLanguage || i18n.language || '').toLowerCase().startsWith('zh');
  const baseId = useId();
  const queryClient = useQueryClient();
  const identity = useCallerIdentity();
  const { hasCapability } = useCapabilities();
  const oauthSyncEnabled = hasCapability('native_oauth_sync');
  const { hash, key: navigation } = useLocation();

  const isOssMode =
    identity.isSingleUserOss ||
    identity.authMode === 'oss' ||
    (!isDaltonAuth && identity.status === 'ready' && !identity.isMultiUserAuth);
  const canFetchSettings = !isOssMode && identity.status === 'ready' && identity.isAdmin;

  const [open, setOpen] = useState(() => hash === '#dalton-team-model-advanced');
  const [openedFor, setOpenedFor] = useState('');
  if (hash === '#dalton-team-model-advanced' && navigation !== openedFor) {
    setOpenedFor(navigation);
    setOpen(true);
  }

  const [drafts, setDrafts] = useState<Partial<Record<ModelPolicyKey, string[]>>>({});
  // Each edited field records the revision active when editing began so concurrent saves never bypass 409.
  const [draftBaseRevisions, setDraftBaseRevisions] = useState<
    Partial<Record<ModelPolicyKey, number>>
  >({});
  const [pendingApplyTarget, setPendingApplyTarget] = useState<PendingApplyTarget | null>(null);
  const snapshotSeqRef = useRef(0);
  const [snapshotSeq, setSnapshotSeq] = useState(0);
  const [notice, setNotice] = useState<{
    tone: 'success' | 'warning' | 'error';
    text: string;
    showRefresh?: boolean;
  } | null>(null);

  const settingsQuery = useQuery<DeploymentSettingsResponse>({
    queryKey: queryKeys.dalton.deploymentSettings(),
    queryFn: async () => {
      const res = await fetchDeploymentSettings();
      snapshotSeqRef.current += 1;
      setSnapshotSeq(snapshotSeqRef.current);
      return res;
    },
    enabled: canFetchSettings,
    retry: false,
  });

  useEffect(() => {
    if (
      !isPendingApplyConfirmed(
        pendingApplyTarget,
        settingsQuery.data,
        snapshotSeq,
        settingsQuery.isError,
      ) ||
      pendingApplyTarget === null
    ) {
      return;
    }
    const confirmedRevision = pendingApplyTarget.revision;
    setPendingApplyTarget(null);
    setNotice({
      tone: 'success',
      text: t('settings:dalton.deploymentCredentials.saveSuccess', {
        revision: confirmedRevision,
      }),
    });
  }, [pendingApplyTarget, settingsQuery.data, settingsQuery.isError, snapshotSeq, t]);

  const providerStatusQuery = useProviderStatus(canFetchSettings && open);
  const catalogQuery = useTeamModelCatalog(canFetchSettings && open);
  const { models: publicModelsData } = useModels();

  const data = settingsQuery.data;
  const fields = data?.fields ?? [];
  const disabledProvidersField = fields.find((f) => f.name === DALTON_DISABLED_PROVIDERS_KEY);
  const assistFallbackField = fields.find((f) => f.name === DALTON_ASSIST_FALLBACK_MODEL_KEY);

  const providerOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const item of providerStatusQuery.data?.providers ?? []) {
      if (!oauthSyncEnabled && isOAuthIdentifier(item.provider)) continue;
      map.set(item.provider, item.display_name || item.provider);
    }
    for (const v of catalogQuery.data?.provider_variants ?? []) {
      if (!oauthSyncEnabled && isOAuthIdentifier(v.provider_slug)) continue;
      if (!map.has(v.provider_slug)) {
        map.set(v.provider_slug, v.display_name || v.provider_slug);
      }
    }
    const catalogIndex = indexCatalog(publicModelsData?.provider_catalog ?? []);
    for (const [providerId, row] of catalogIndex.rows) {
      if (!oauthSyncEnabled && isOAuthIdentifier(providerId)) continue;
      if (!map.has(providerId)) {
        const regionVariant = row.entry.region_variants?.find((v) => v.provider === providerId);
        map.set(providerId, regionVariant?.display_name || row.entry.display_name || providerId);
      }
    }
    for (const m of catalogQuery.data?.models ?? []) {
      if (!oauthSyncEnabled && isOAuthIdentifier(m.provider)) continue;
      if (!map.has(m.provider)) {
        map.set(m.provider, m.provider_display_name || m.provider);
      }
    }
    return [...map.entries()]
      .map(([provider, displayName]) => ({ provider, displayName }))
      .sort((a, b) => a.displayName.localeCompare(b.displayName));
  }, [
    providerStatusQuery.data?.providers,
    catalogQuery.data?.provider_variants,
    catalogQuery.data?.models,
    publicModelsData?.provider_catalog,
    oauthSyncEnabled,
  ]);

  const providerNameMap = useMemo(
    () => new Map(providerOptions.map((opt) => [opt.provider, opt.displayName])),
    [providerOptions],
  );

  const assistModelGroups = useMemo(() => {
    const groups = new Map<
      string,
      { provider: string; displayName: string; models: Array<{ key: string; label: string }> }
    >();
    const seen = new Set<string>();

    for (const m of catalogQuery.data?.models ?? []) {
      if (!m.assist_fallback_eligible) continue;
      if (seen.has(m.model_key)) continue;
      seen.add(m.model_key);
      let group = groups.get(m.provider);
      if (!group) {
        group = {
          provider: m.provider,
          displayName: m.provider_display_name || providerNameMap.get(m.provider) || m.provider,
          models: [],
        };
        groups.set(m.provider, group);
      }
      group.models.push({ key: m.model_key, label: m.display_name || m.model_key });
    }

    return [...groups.values()]
      .map((g) => ({
        ...g,
        models: [...g.models].sort((a, b) => a.label.localeCompare(b.label)),
      }))
      .sort((a, b) => a.displayName.localeCompare(b.displayName));
  }, [catalogQuery.data?.models, providerNameMap]);

  const modelLabelMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const group of assistModelGroups) {
      for (const m of group.models) {
        map.set(m.key, m.label);
      }
    }
    return map;
  }, [assistModelGroups]);

  const saveMutation = useMutation({
    mutationFn: async (vars: {
      key: ModelPolicyKey;
      value: string | null;
      expectedRevision: number;
    }) => {
      return updateDeploymentSettings({
        expected_revision: vars.expectedRevision,
        values: { [vars.key]: vars.value },
      });
    },
    onSuccess: (res, vars) => {
      setDrafts((prev) => {
        if (!(vars.key in prev)) return prev;
        const next = { ...prev };
        delete next[vars.key];
        return next;
      });
      // Our own save bumps the shared revision: the other field's draft made on the same snapshot stays current.
      setDraftBaseRevisions((prev) => {
        const next = { ...clearDraftBaseRevisions(prev, [vars.key]) };
        for (const k of Object.keys(next) as ModelPolicyKey[]) {
          if (next[k] === vars.expectedRevision) next[k] = res.revision;
        }
        return next;
      });
      const targetRevision = res.revision;
      const savedAtSeq = snapshotSeqRef.current;
      setPendingApplyTarget((prev) => mergePendingApplyTarget(prev, targetRevision, savedAtSeq));
      setNotice({
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.savePendingApply', {
          revision: targetRevision,
        }),
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.deploymentSettings() });
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.providersStatus() });
      void queryClient.invalidateQueries({ queryKey: queryKeys.models.all });
    },
    onError: (err) => {
      const parsed = parseDeploymentSettingsError(err);
      if (parsed.status === 409 && parsed.code === 'revision_conflict') {
        setNotice({
          tone: 'warning',
          text: t('settings:dalton.deploymentCredentials.errRevisionConflict'),
          showRefresh: true,
        });
        return;
      }
      if (parsed.status === 503 && parsed.code === 'encryption_key_unconfigured') {
        setNotice({
          tone: 'warning',
          text: t('settings:dalton.deploymentCredentials.errEncryptionUnconfigured'),
        });
        return;
      }
      if (parsed.status === 403) {
        setNotice({
          tone: 'warning',
          text: t('settings:adminRequiredDesc'),
        });
        return;
      }
      const firstErr = parsed.errors[0];
      if (firstErr?.reason === 'invalid_provider_id') {
        setNotice({
          tone: 'error',
          text: t('settings:dalton.deploymentCredentials.errInvalidProviderId'),
        });
        return;
      }
      if (firstErr?.reason === 'forbidden_model_variant' || firstErr?.reason === 'unknown_model') {
        setNotice({
          tone: 'error',
          text: t('settings:dalton.deploymentCredentials.errInvalidAssistModel'),
        });
        return;
      }
      setNotice({
        tone: 'error',
        text: t('settings:dalton.deploymentCredentials.errSaveGeneric'),
      });
    },
  });

  if (canFetchSettings && !data && settingsQuery.isError) {
    return (
      <DaltonInlineNotice
        tone="warning"
        testId="team-model-advanced-load-error"
        action={
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="tap-target h-7 text-xs"
            disabled={settingsQuery.isFetching}
            onClick={() => {
              void settingsQuery.refetch();
            }}
          >
            {t('settings:dalton.deploymentCredentials.reloadLatest')}
          </Button>
        }
      >
        {t('settings:dalton.deploymentCredentials.loadError')}
      </DaltonInlineNotice>
    );
  }

  if (!canFetchSettings || !data || (!disabledProvidersField && !assistFallbackField)) {
    return null;
  }

  const showPendingApplyBanner = isPendingApplyActive(
    pendingApplyTarget,
    data,
    snapshotSeq,
    settingsQuery.isError,
  );
  const pendingBannerRevision = Math.max(pendingApplyTarget?.revision ?? 0, data.revision);

  const getCurrentList = (key: ModelPolicyKey, field: DeploymentSettingField): string[] =>
    key in drafts ? (drafts[key] ?? []) : parseCsvList(field.value);

  const setListDraft = (key: ModelPolicyKey, next: string[]) => {
    setNotice(null);
    setDrafts((prev) => ({ ...prev, [key]: next }));
    setDraftBaseRevisions((prev) => recordDraftBaseRevision(prev, key, data.revision));
  };

  const discardFieldDraft = (key: ModelPolicyKey) => {
    setDrafts((prev) => {
      if (!(key in prev)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    setDraftBaseRevisions((prev) => clearDraftBaseRevisions(prev, [key]));
  };

  const rebaselineFieldDraft = (key: ModelPolicyKey) => {
    setDraftBaseRevisions((prev) => ({ ...prev, [key]: data.revision }));
  };

  const handleSave = (key: ModelPolicyKey, field: DeploymentSettingField) => {
    if (isDraftRevisionStale(draftBaseRevisions, key, data.revision)) return;
    const list = getCurrentList(key, field);
    saveMutation.mutate({
      key,
      value: list.length > 0 ? list.join(',') : null,
      expectedRevision: resolveExpectedRevision(draftBaseRevisions, key, data.revision),
    });
  };

  const handleReset = (key: ModelPolicyKey) => {
    if (isDraftRevisionStale(draftBaseRevisions, key, data.revision)) return;
    setNotice(null);
    saveMutation.mutate({
      key,
      value: null,
      expectedRevision: resolveExpectedRevision(draftBaseRevisions, key, data.revision),
    });
  };

  const renderStaleDraftBanner = (key: ModelPolicyKey) => (
    <DeploymentStaleDraftNotice
      groupKey={key}
      baseRevision={draftBaseRevisions[key]}
      currentRevision={data.revision}
      onDiscard={() => discardFieldDraft(key)}
      onRebase={() => rebaselineFieldDraft(key)}
    />
  );

  const renderSelectedTags = (
    key: ModelPolicyKey,
    items: Array<{ id: string; text: string; removeLabel: string }>,
    readonly: boolean,
    busy: boolean,
    onRemove: (id: string) => void,
  ) => {
    if (items.length === 0) return null;
    return (
      <div className="flex flex-wrap items-center gap-1.5">
        {items.map((item) => (
          <DaltonStatusBadge
            key={item.id}
            tone="neutral"
            testId={`chip-${key}-${item.id}`}
            label={
              <span className="inline-flex max-w-full items-center gap-1 whitespace-normal break-all text-xs font-normal">
                <span>{item.text}</span>
                {!readonly && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => onRemove(item.id)}
                    className="tap-target ml-0.5 hover:opacity-70"
                    style={{ color: 'var(--color-text-tertiary)' }}
                    aria-label={t('settings:dalton.teamModelAdvanced.removeItem', {
                      item: item.removeLabel,
                    })}
                    data-testid={`remove-${key}-${item.id}`}
                  >
                    &times;
                  </button>
                )}
              </span>
            }
          />
        ))}
      </div>
    );
  };

  const renderDisabledProvidersRow = (field: DeploymentSettingField) => {
    const selected = getCurrentList(DALTON_DISABLED_PROVIDERS_KEY, field);
    const selectedSet = new Set(selected);
    const available = providerOptions.filter((opt) => !selectedSet.has(opt.provider));
    const label = isZh ? field.label_zh : field.label_en;
    const busy = saveMutation.isPending;
    const isDirty = DALTON_DISABLED_PROVIDERS_KEY in drafts;
    const stale = isDraftRevisionStale(
      draftBaseRevisions,
      DALTON_DISABLED_PROVIDERS_KEY,
      data.revision,
    );

    return (
      <div
        className="space-y-2.5"
        data-testid={`team-model-policy-${DALTON_DISABLED_PROVIDERS_KEY}`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label
            htmlFor={`${baseId}-disabled-providers`}
            className="text-xs font-medium text-[var(--color-text-primary)]"
          >
            {label}
          </label>
          <DaltonStatusBadge
            tone={SOURCE_TONE[field.source]}
            dot
            label={sourceBadgeLabel(field.source, t)}
            testId={`source-badge-${DALTON_DISABLED_PROVIDERS_KEY}`}
          />
        </div>

        {renderStaleDraftBanner(DALTON_DISABLED_PROVIDERS_KEY)}

        {field.source === 'env' && (
          <p
            className="text-xs text-[var(--color-text-tertiary)]"
            data-testid={`env-locked-notice-${DALTON_DISABLED_PROVIDERS_KEY}`}
          >
            {t('settings:dalton.deploymentCredentials.envLockedHint')}
          </p>
        )}

        {renderSelectedTags(
          DALTON_DISABLED_PROVIDERS_KEY,
          selected.map((providerId) => {
            const displayName = providerNameMap.get(providerId) ?? providerId;
            return {
              id: providerId,
              text: displayName !== providerId ? `${displayName} (${providerId})` : providerId,
              removeLabel: displayName,
            };
          }),
          field.readonly,
          busy,
          (providerId) =>
            setListDraft(
              DALTON_DISABLED_PROVIDERS_KEY,
              selected.filter((p) => p !== providerId),
            ),
        )}

        <div className="flex flex-wrap items-center gap-2">
          <Select
            id={`${baseId}-disabled-providers`}
            value=""
            disabled={field.readonly || busy || available.length === 0}
            onChange={(e) => {
              const nextProvider = e.target.value;
              if (!nextProvider || selectedSet.has(nextProvider)) return;
              setListDraft(DALTON_DISABLED_PROVIDERS_KEY, [...selected, nextProvider]);
            }}
            className="flex-1 min-w-[200px] md:[&>select]:h-8"
            data-testid={`select-${DALTON_DISABLED_PROVIDERS_KEY}`}
          >
            <option value="">
              {available.length === 0
                ? t('settings:dalton.teamModelAdvanced.noMoreProviders')
                : t('settings:dalton.teamModelAdvanced.addProviderPlaceholder')}
            </option>
            {available.map((opt) => (
              <option key={opt.provider} value={opt.provider}>
                {opt.displayName !== opt.provider
                  ? `${opt.displayName} (${opt.provider})`
                  : opt.provider}
              </option>
            ))}
          </Select>

          <Button
            type="button"
            size="sm"
            disabled={field.readonly || stale || busy || !isDirty}
            onClick={() => handleSave(DALTON_DISABLED_PROVIDERS_KEY, field)}
            data-testid={`save-${DALTON_DISABLED_PROVIDERS_KEY}-btn`}
          >
            {t('settings:dalton.deploymentCredentials.saveSetting')}
          </Button>
          {field.source === 'saved' && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={stale || busy}
              onClick={() => handleReset(DALTON_DISABLED_PROVIDERS_KEY)}
              data-testid={`clear-${DALTON_DISABLED_PROVIDERS_KEY}-btn`}
            >
              {t('settings:dalton.deploymentCredentials.restoreDefault')}
            </Button>
          )}
        </div>

        <p
          className="text-xs text-[var(--color-text-tertiary)]"
          data-testid={`hint-${DALTON_DISABLED_PROVIDERS_KEY}`}
        >
          {t('settings:dalton.deploymentCredentials.disabledProvidersHint')}
        </p>
      </div>
    );
  };

  const renderAssistFallbackRow = (field: DeploymentSettingField) => {
    const selected = getCurrentList(DALTON_ASSIST_FALLBACK_MODEL_KEY, field);
    const selectedSet = new Set(selected);
    const availableGroups = assistModelGroups
      .map((g) => ({
        ...g,
        models: g.models.filter((m) => !selectedSet.has(m.key)),
      }))
      .filter((g) => g.models.length > 0);
    const label = isZh ? field.label_zh : field.label_en;
    const busy = saveMutation.isPending;
    const isDirty = DALTON_ASSIST_FALLBACK_MODEL_KEY in drafts;
    const stale = isDraftRevisionStale(
      draftBaseRevisions,
      DALTON_ASSIST_FALLBACK_MODEL_KEY,
      data.revision,
    );
    const isCatalogLoading = catalogQuery.isPending && !catalogQuery.data;
    const isCatalogError = catalogQuery.isError && !catalogQuery.data;

    return (
      <div
        className="space-y-2.5"
        data-testid={`team-model-policy-${DALTON_ASSIST_FALLBACK_MODEL_KEY}`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label
            htmlFor={`${baseId}-assist-fallback`}
            className="text-xs font-medium text-[var(--color-text-primary)]"
          >
            {label}
          </label>
          <DaltonStatusBadge
            tone={SOURCE_TONE[field.source]}
            dot
            label={sourceBadgeLabel(field.source, t)}
            testId={`source-badge-${DALTON_ASSIST_FALLBACK_MODEL_KEY}`}
          />
        </div>

        {renderStaleDraftBanner(DALTON_ASSIST_FALLBACK_MODEL_KEY)}

        {field.source === 'env' && (
          <p
            className="text-xs text-[var(--color-text-tertiary)]"
            data-testid={`env-locked-notice-${DALTON_ASSIST_FALLBACK_MODEL_KEY}`}
          >
            {t('settings:dalton.deploymentCredentials.envLockedHint')}
          </p>
        )}

        {renderSelectedTags(
          DALTON_ASSIST_FALLBACK_MODEL_KEY,
          selected.map((modelKey) => {
            const displayLabel = modelLabelMap.get(modelKey) ?? modelKey;
            return {
              id: modelKey,
              text: displayLabel,
              removeLabel: displayLabel,
            };
          }),
          field.readonly,
          busy,
          (modelKey) =>
            setListDraft(
              DALTON_ASSIST_FALLBACK_MODEL_KEY,
              selected.filter((m) => m !== modelKey),
            ),
        )}

        <div className="flex flex-wrap items-center gap-2">
          <Select
            id={`${baseId}-assist-fallback`}
            value=""
            disabled={field.readonly || busy || isCatalogLoading || availableGroups.length === 0}
            onChange={(e) => {
              const nextModel = e.target.value;
              if (!nextModel || selectedSet.has(nextModel)) return;
              setListDraft(DALTON_ASSIST_FALLBACK_MODEL_KEY, [...selected, nextModel]);
            }}
            className="flex-1 min-w-[200px] md:[&>select]:h-8"
            data-testid={`select-${DALTON_ASSIST_FALLBACK_MODEL_KEY}`}
          >
            <option value="">
              {isCatalogLoading
                ? t('settings:dalton.teamCatalog.loading')
                : isCatalogError
                  ? t('settings:dalton.teamCatalog.loadFailed')
                  : availableGroups.length === 0
                    ? t('settings:dalton.teamModelAdvanced.noMoreModels')
                    : t('settings:dalton.teamModelAdvanced.addModelPlaceholder')}
            </option>
            {availableGroups.map((group) => (
              <optgroup key={group.provider} label={group.displayName}>
                {group.models.map((m) => (
                  <option key={m.key} value={m.key}>
                    {m.label}
                  </option>
                ))}
              </optgroup>
            ))}
          </Select>

          <Button
            type="button"
            size="sm"
            disabled={field.readonly || stale || busy || !isDirty}
            onClick={() => handleSave(DALTON_ASSIST_FALLBACK_MODEL_KEY, field)}
            data-testid={`save-${DALTON_ASSIST_FALLBACK_MODEL_KEY}-btn`}
          >
            {t('settings:dalton.deploymentCredentials.saveSetting')}
          </Button>
          {field.source === 'saved' && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={stale || busy}
              onClick={() => handleReset(DALTON_ASSIST_FALLBACK_MODEL_KEY)}
              data-testid={`clear-${DALTON_ASSIST_FALLBACK_MODEL_KEY}-btn`}
            >
              {t('settings:dalton.deploymentCredentials.restoreDefault')}
            </Button>
          )}
        </div>

        <p
          className="text-xs text-[var(--color-text-tertiary)]"
          data-testid={`hint-${DALTON_ASSIST_FALLBACK_MODEL_KEY}`}
        >
          {t('settings:dalton.deploymentCredentials.assistFallbackHint')}
        </p>
      </div>
    );
  };

  return (
    <DaltonSettingsCard
      id="dalton-team-model-advanced"
      testId="dalton-team-model-advanced-card"
      title={t('settings:dalton.teamModelAdvancedLabel')}
      description={t('settings:dalton.teamModelAdvancedDesc')}
      layout="padded"
    >
      <DaltonAdvancedFold
        testId="team-model-advanced"
        open={open}
        onOpenChange={setOpen}
      >
        <div className="space-y-5 pt-1">
          {showPendingApplyBanner && (
            <DaltonInlineNotice
              tone="warning"
              testId="team-model-advanced-pending-apply-banner"
              action={
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="tap-target h-7 text-xs"
                  disabled={settingsQuery.isFetching}
                  onClick={() => {
                    void settingsQuery.refetch();
                  }}
                  data-testid="team-model-advanced-pending-refresh-btn"
                >
                  {t('settings:dalton.deploymentCredentials.reloadLatest')}
                </Button>
              }
            >
              {t('settings:dalton.deploymentCredentials.pendingApplyBanner', {
                revision: pendingBannerRevision,
              })}
            </DaltonInlineNotice>
          )}

          {notice && (
            <DaltonInlineNotice
              tone={notice.tone}
              testId="team-model-advanced-notice"
              action={
                notice.showRefresh ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="tap-target h-7 text-xs"
                    onClick={() =>
                      refreshAfterRevisionConflict({
                        clearNotice: () => setNotice(null),
                        refetch: settingsQuery.refetch,
                      })
                    }
                    data-testid="team-model-advanced-conflict-refresh-btn"
                  >
                    {t('settings:dalton.deploymentCredentials.reloadLatest')}
                  </Button>
                ) : undefined
              }
            >
              {notice.text}
            </DaltonInlineNotice>
          )}

          {disabledProvidersField && renderDisabledProvidersRow(disabledProvidersField)}

          {disabledProvidersField && assistFallbackField && (
            <hr className="border-[var(--color-border-muted)]" />
          )}

          {assistFallbackField && renderAssistFallbackRow(assistFallbackField)}
        </div>
      </DaltonAdvancedFold>
    </DaltonSettingsCard>
  );
}

export default TeamModelAdvancedCard;
