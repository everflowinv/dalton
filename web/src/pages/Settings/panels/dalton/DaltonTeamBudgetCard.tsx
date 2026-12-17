import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCapabilities, type CapabilityId } from '@/hooks/useCapabilities';
import { useLocale } from '@/hooks/useLocale';
import {
  canShowDaltonTeamBudgetCard,
  diffOptionalCapUpdates,
  isBudgetGateOff,
  isExplicitZeroInput,
  parseOptionalNonNegativeCapInput,
  parseOptionalNonNegativeIntegerInput,
  resolveBudgetSaveErrorKey,
  selectGateAwareWarningKey,
} from '@/lib/dalton/budgetSettings';
import {
  clearDraftBaseRevisions,
  fetchConnectorDailyQuotas,
  parseDeploymentSettingsError,
  recordDraftBaseRevision,
  refreshAfterRevisionConflict,
  resolveExpectedRevision,
  updateConnectorDailyQuotas,
  type ConnectorDailyQuotaItem,
  type ConnectorDailyQuotaOverrideUpdate,
  type ConnectorDailyQuotasResponse,
} from '@/lib/dalton/deploymentCredentials';
import { DeploymentStaleDraftNotice } from '@/lib/dalton/DeploymentSettingsNotice';
import { queryKeys } from '@/lib/queryKeys';
import { SettingRow } from '@/pages/Settings/components/SettingsLayout';
import {
  DaltonInlineNotice,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { useDaltonBudget, useUpdateDaltonBudget } from '../../hooks/useOpenClaw';
import type { DaltonBudgetSettings } from '../../utils/daltonApi';
import type { DaltonSettingVisibilityContext } from './DaltonCosSharingCard';

function localizedConnectorLabel(item: ConnectorDailyQuotaItem, isZh: boolean): string {
  return (isZh ? item.label_zh : item.label_en) || item.connector_id;
}

type ConnectorQuotaDraftGroup = 'connector_quotas';
const CONNECTOR_QUOTA_DRAFT_GROUP: ConnectorQuotaDraftGroup = 'connector_quotas';

/**
 * Admin-only team budget settings card (Team Management -> Members & Access in multi-user mode;
 * Usage & Budget in single-user OSS mode). Edits new-member default daily budget and company
 * automated-task cash cap without touching personal caps.
 */
export function DaltonTeamBudgetCard({
  ctx,
  cardId = 'dalton-team-budget',
}: {
  ctx: DaltonSettingVisibilityContext | null;
  cardId?: string;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  const isZh = locale.toLowerCase().startsWith('zh');
  const queryClient = useQueryClient();
  const allowed = canShowDaltonTeamBudgetCard(ctx);
  const connectorQuotasEnabled = allowed && isDaltonAuth;

  const { capabilities: liveCapabilities } = useCapabilities({ enabled: connectorQuotasEnabled });
  const activeCapabilities = ctx?.capabilities ?? liveCapabilities;

  const budgetQuery = useDaltonBudget(allowed);
  const updateBudget = useUpdateDaltonBudget();

  const quotaQuery = useQuery<ConnectorDailyQuotasResponse>({
    queryKey: queryKeys.dalton.connectorDailyQuotas(),
    queryFn: fetchConnectorDailyQuotas,
    enabled: connectorQuotasEnabled,
    staleTime: 15_000,
    retry: false,
  });

  const updateConnectorQuotas = useMutation({
    mutationFn: updateConnectorDailyQuotas,
    onSuccess: (res) => {
      queryClient.setQueryData<ConnectorDailyQuotasResponse>(
        queryKeys.dalton.connectorDailyQuotas(),
        (prev) => ({
          revision: res.revision,
          encryption_configured: prev?.encryption_configured ?? true,
          connectors: res.connectors,
        }),
      );
    },
  });

  const [companyUnattendedCashCapInput, setCompanyUnattendedCashCapInput] = useState('');
  const [companyUnattendedCashCapDirty, setCompanyUnattendedCashCapDirty] = useState(false);
  const [newMemberCapInput, setNewMemberCapInput] = useState('');
  const [internalNotionalCapInput, setInternalNotionalCapInput] = useState('');
  const [externalNotionalCapInput, setExternalNotionalCapInput] = useState('');
  const [quotaDrafts, setQuotaDrafts] = useState<
    Record<string, Partial<{ internal: string; external: string }>>
  >({});
  const [quotaDraftBaseRevisions, setQuotaDraftBaseRevisions] = useState<
    Partial<Record<ConnectorQuotaDraftGroup, number>>
  >({});
  const [budgetSaved, setBudgetSaved] = useState(false);
  const [quotaSaved, setQuotaSaved] = useState(false);
  const [syncingQuotasAfterBudgetSave, setSyncingQuotasAfterBudgetSave] = useState(false);
  const [budgetError, setBudgetError] = useState<string | null>(null);

  const newMemberCapInputRef = useRef<HTMLInputElement>(null);
  const internalNotionalCapInputRef = useRef<HTMLInputElement>(null);
  const externalNotionalCapInputRef = useRef<HTMLInputElement>(null);
  const companyUnattendedCashCapInputRef = useRef<HTMLInputElement>(null);
  const quotaInputRefs = useRef<Record<string, HTMLInputElement | null>>({});

  const settings = budgetQuery.data;
  const baselineRef = useRef<DaltonBudgetSettings | null>(null);

  const applySettings = useCallback((loaded: DaltonBudgetSettings) => {
    baselineRef.current = loaded;
    if (loaded.company_unattended_cash_daily_cap_usd !== undefined) {
      setCompanyUnattendedCashCapInput(
        loaded.company_unattended_cash_daily_cap_usd != null
          ? String(loaded.company_unattended_cash_daily_cap_usd)
          : '10',
      );
    } else {
      setCompanyUnattendedCashCapInput('');
    }
    setNewMemberCapInput(
      loaded.new_member_daily_cap_usd != null ? String(loaded.new_member_daily_cap_usd) : '',
    );
    setInternalNotionalCapInput(
      loaded.internal_notional_daily_cap_usd != null
        ? String(loaded.internal_notional_daily_cap_usd)
        : '',
    );
    setExternalNotionalCapInput(
      loaded.external_notional_daily_cap_usd != null
        ? String(loaded.external_notional_daily_cap_usd)
        : '',
    );
    setCompanyUnattendedCashCapDirty(false);
  }, []);

  const clearQuotaDrafts = useCallback(() => {
    setQuotaDrafts({});
    setQuotaDraftBaseRevisions((prev) =>
      clearDraftBaseRevisions(prev, [CONNECTOR_QUOTA_DRAFT_GROUP]),
    );
  }, []);

  const getQuotaInputValue = (
    item: ConnectorDailyQuotaItem,
    tier: 'internal' | 'external',
  ): string => {
    const draftVal = quotaDrafts[item.connector_id]?.[tier];
    if (draftVal !== undefined) return draftVal;
    const override = tier === 'internal' ? item.override_internal : item.override_external;
    return override != null ? String(override) : '';
  };

  const handleQuotaInputChange = (
    cid: string,
    tier: 'internal' | 'external',
    nextVal: string,
  ) => {
    setQuotaDrafts((prev) => ({
      ...prev,
      [cid]: { ...prev[cid], [tier]: nextVal },
    }));
    if (quotaQuery.data !== undefined) {
      setQuotaDraftBaseRevisions((prev) =>
        recordDraftBaseRevision(prev, CONNECTOR_QUOTA_DRAFT_GROUP, quotaQuery.data.revision),
      );
    }
    setBudgetSaved(false);
    setQuotaSaved(false);
  };

  useEffect(() => {
    if (settings) applySettings(settings);
  }, [settings, applySettings]);

  const visibleConnectors = useMemo(() => {
    const items = quotaQuery.data?.connectors ?? [];
    return items.filter((item) => {
      const req = item.required_capabilities;
      if (!req || req.length === 0) return true;
      return item.require_all_capabilities
        ? req.every((cap) => activeCapabilities.has(cap as CapabilityId))
        : req.some((cap) => activeCapabilities.has(cap as CapabilityId));
    });
  }, [quotaQuery.data, activeCapabilities]);
  const quotaEncryptionReady = quotaQuery.data?.encryption_configured ?? true;

  const cashFallbackEnabled = settings?.unattended_cash_fallback_enabled === true;
  const showCompanyCashCap =
    cashFallbackEnabled &&
    (allowed || settings?.company_unattended_cash_daily_cap_usd !== undefined);
  // The backend returns the team values to admins only.
  const showNewMemberCap = settings?.new_member_daily_cap_usd !== undefined;
  const showInternalNotionalCap = settings?.internal_notional_daily_cap_usd !== undefined;
  const showExternalNotionalCap = settings?.external_notional_daily_cap_usd !== undefined;
  const showBudgetRows =
    showCompanyCashCap ||
    showNewMemberCap ||
    showInternalNotionalCap ||
    showExternalNotionalCap;
  const isExplicitZeroNewMemberCap = isExplicitZeroInput(newMemberCapInput);
  const isExplicitZeroInternalNotionalCap = isExplicitZeroInput(internalNotionalCapInput);
  const isExplicitZeroExternalNotionalCap = isExplicitZeroInput(externalNotionalCapInput);
  const gateOff = isBudgetGateOff(settings);

  if (!allowed) return null;
  if (
    !budgetQuery.isLoading &&
    !budgetQuery.isError &&
    !showBudgetRows &&
    visibleConnectors.length === 0
  ) {
    return null;
  }

  const handleSaveTeamBudget = async () => {
    setBudgetSaved(false);
    setQuotaSaved(false);
    setBudgetError(null);
    const baseline = baselineRef.current;

    if (
      cashFallbackEnabled &&
      showCompanyCashCap &&
      companyUnattendedCashCapInputRef.current?.validity?.badInput
    ) {
      setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
      return;
    }

    let parsedCompanyUnattendedCashCap: number | undefined;
    if (cashFallbackEnabled && showCompanyCashCap && companyUnattendedCashCapDirty) {
      const trimmed = companyUnattendedCashCapInput.trim();
      if (trimmed !== '') {
        const n = Number(trimmed);
        if (!Number.isFinite(n) || n < 0) {
          setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
          return;
        }
        if (
          baseline?.company_unattended_cash_daily_cap_usd == null ||
          n !== baseline.company_unattended_cash_daily_cap_usd
        ) {
          parsedCompanyUnattendedCashCap = n;
        }
      }
    }

    const optionalFields: Array<
      [
        'new_member_daily_cap_usd' | 'internal_notional_daily_cap_usd' | 'external_notional_daily_cap_usd',
        boolean,
        string,
        HTMLInputElement | null,
      ]
    > = [
      ['new_member_daily_cap_usd', showNewMemberCap, newMemberCapInput, newMemberCapInputRef.current],
      [
        'internal_notional_daily_cap_usd',
        showInternalNotionalCap,
        internalNotionalCapInput,
        internalNotionalCapInputRef.current,
      ],
      [
        'external_notional_daily_cap_usd',
        showExternalNotionalCap,
        externalNotionalCapInput,
        externalNotionalCapInputRef.current,
      ],
    ];
    const parsedOptional: Partial<
      Record<
        'new_member_daily_cap_usd' | 'internal_notional_daily_cap_usd' | 'external_notional_daily_cap_usd',
        number | null
      >
    > = {};
    for (const [field, visible, raw, inputEl] of optionalFields) {
      if (!visible) continue;
      const parsed = parseOptionalNonNegativeCapInput(raw, inputEl?.validity?.badInput);
      if (!parsed.ok) {
        setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
        return;
      }
      parsedOptional[field] = parsed.value;
    }
    const optionalPatch = diffOptionalCapUpdates(parsedOptional, baseline);

    const quotaOverridesPatch: Record<string, ConnectorDailyQuotaOverrideUpdate> = {};
    if (visibleConnectors.length > 0 && quotaEncryptionReady) {
      for (const item of visibleConnectors) {
        const cid = item.connector_id;
        const parsedInt = parseOptionalNonNegativeIntegerInput(
          getQuotaInputValue(item, 'internal'),
          quotaInputRefs.current[`${cid}:internal`]?.validity?.badInput,
        );
        const parsedExt = parseOptionalNonNegativeIntegerInput(
          getQuotaInputValue(item, 'external'),
          quotaInputRefs.current[`${cid}:external`]?.validity?.badInput,
        );
        if (!parsedInt.ok || !parsedExt.ok) {
          setBudgetError(t('settings:dalton.budget.errors.invalidConnectorQuota'));
          return;
        }
        const entryPatch: ConnectorDailyQuotaOverrideUpdate = {};
        if (parsedInt.value !== (item.override_internal ?? null)) {
          entryPatch.internal = parsedInt.value;
        }
        if (parsedExt.value !== (item.override_external ?? null)) {
          entryPatch.external = parsedExt.value;
        }
        if (Object.keys(entryPatch).length > 0) {
          quotaOverridesPatch[cid] = entryPatch;
        }
      }
    }

    const hasBudgetChanges =
      parsedCompanyUnattendedCashCap !== undefined || Object.keys(optionalPatch).length > 0;
    const hasQuotaChanges = Object.keys(quotaOverridesPatch).length > 0;

    try {
      // Save connector daily quotas BEFORE team budget: team budget writes bump the shared
      // deployment_settings revision without checking expected_revision, so saving quotas first
      // avoids self-inflicted 409 revision conflicts when both are edited together.
      if (hasQuotaChanges) {
        const currentRevision = quotaQuery.data?.revision;
        const expectedRevision =
          currentRevision !== undefined
            ? resolveExpectedRevision(
                quotaDraftBaseRevisions,
                CONNECTOR_QUOTA_DRAFT_GROUP,
                currentRevision,
              )
            : null;
        await updateConnectorQuotas.mutateAsync({
          expected_revision: expectedRevision,
          overrides: quotaOverridesPatch,
        });
        clearQuotaDrafts();
        setQuotaSaved(true);
      }
      if (hasBudgetChanges || !hasQuotaChanges) {
        const saved = await updateBudget.mutateAsync({
          ...(parsedCompanyUnattendedCashCap !== undefined
            ? { company_unattended_cash_daily_cap_usd: parsedCompanyUnattendedCashCap }
            : {}),
          ...optionalPatch,
        });
        applySettings(saved);
        if (hasBudgetChanges && connectorQuotasEnabled) {
          setSyncingQuotasAfterBudgetSave(true);
          try {
            await quotaQuery.refetch();
          } finally {
            setSyncingQuotasAfterBudgetSave(false);
          }
        }
      }
      setBudgetSaved(true);
    } catch (err) {
      const parsedDeploymentErr = parseDeploymentSettingsError(err);
      if (parsedDeploymentErr.status === 409 && parsedDeploymentErr.code === 'revision_conflict') {
        refreshAfterRevisionConflict({
          clearNotice: () => setBudgetSaved(false),
          refetch: quotaQuery.refetch,
        });
        setBudgetError(t('settings:dalton.budget.errors.connectorQuotaConflict'));
        return;
      }
      if (
        parsedDeploymentErr.status === 503 &&
        parsedDeploymentErr.code === 'encryption_not_configured'
      ) {
        setBudgetError(t('settings:dalton.budget.errors.encryptionMissing'));
        return;
      }
      if (parsedDeploymentErr.status === 422 && parsedDeploymentErr.code === 'validation_error') {
        setBudgetError(t('settings:dalton.budget.errors.invalidConnectorQuota'));
        return;
      }
      setBudgetError(t(resolveBudgetSaveErrorKey(err)));
    }
  };

  const isSaving =
    updateBudget.isPending || updateConnectorQuotas.isPending || syncingQuotasAfterBudgetSave;

  return (
    <DaltonSettingsCard
      id={cardId}
      testId="dalton-team-budget-card"
      title={t('settings:dalton.teamBudget.title')}
      description={t('settings:dalton.teamBudget.description')}
      layout="padded"
      bodyClassName="space-y-5"
      action={
        <DaltonRefreshButton
          busy={budgetQuery.isFetching || quotaQuery.isFetching}
          onClick={() => {
            void budgetQuery.refetch();
            if (connectorQuotasEnabled) void quotaQuery.refetch();
          }}
        />
      }
    >
      {budgetQuery.isLoading ? (
        <DaltonLoadingRow label={t('dalton.common.loading')} />
      ) : budgetQuery.isError ? (
        <DaltonInlineNotice tone="error">{t('dalton.common.loadFailed')}</DaltonInlineNotice>
      ) : (
        <>
          {showBudgetRows && (
            <div
              className="rounded-md border divide-y"
              style={{
                borderColor: 'var(--color-border-muted)',
                backgroundColor: 'var(--color-bg-elevated)',
              }}
            >
            {showNewMemberCap && (
              <div>
                <SettingRow
                  id="dalton-budget-new-member-cap"
                  label={t('settings:dalton.budget.newMemberDailyCapLabel')}
                  description={t('settings:dalton.budget.newMemberDailyCapHint')}
                  htmlFor="dalton-budget-new-member-cap-input"
                >
                  <Input
                    ref={newMemberCapInputRef}
                    id="dalton-budget-new-member-cap-input"
                    data-testid="dalton-budget-new-member-cap-input"
                    type="number"
                    min="0"
                    step="1"
                    placeholder="—"
                    value={newMemberCapInput}
                    onChange={(e) => {
                      setNewMemberCapInput(e.target.value);
                      setBudgetSaved(false);
                    }}
                    className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                  />
                </SettingRow>
                {isExplicitZeroNewMemberCap && (
                  <div className="px-4 pb-3">
                    <DaltonInlineNotice
                      tone="warning"
                      testId="dalton-budget-new-member-cap-zero-warning"
                    >
                      {gateOff
                        ? t('settings:dalton.budget.newMemberDailyCapZeroWarningGateOff')
                        : t('settings:dalton.budget.newMemberDailyCapZeroWarning')}
                    </DaltonInlineNotice>
                  </div>
                )}
              </div>
            )}

            {showInternalNotionalCap && (
              <div>
                <SettingRow
                  id="dalton-budget-internal-notional-cap"
                  label={t('settings:dalton.budget.internalNotionalDailyCapLabel')}
                  description={t('settings:dalton.budget.internalNotionalDailyCapHint')}
                  htmlFor="dalton-budget-internal-notional-cap-input"
                >
                  <Input
                    ref={internalNotionalCapInputRef}
                    id="dalton-budget-internal-notional-cap-input"
                    data-testid="dalton-budget-internal-notional-cap-input"
                    type="number"
                    min="0"
                    step="1"
                    placeholder={t('settings:dalton.members.limitUnlimited')}
                    value={internalNotionalCapInput}
                    onChange={(e) => {
                      setInternalNotionalCapInput(e.target.value);
                      setBudgetSaved(false);
                    }}
                    className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                  />
                </SettingRow>
                {isExplicitZeroInternalNotionalCap && (
                  <div className="px-4 pb-3">
                    <DaltonInlineNotice
                      tone="warning"
                      testId="dalton-budget-internal-notional-cap-zero-warning"
                    >
                      {t(
                        selectGateAwareWarningKey(
                          gateOff,
                          'settings:dalton.budget.teamNotionalDailyCapZeroWarning',
                          'settings:dalton.budget.teamNotionalDailyCapZeroWarningGateOff',
                        ),
                      )}
                    </DaltonInlineNotice>
                  </div>
                )}
              </div>
            )}

            {showExternalNotionalCap && (
              <div>
                <SettingRow
                  id="dalton-budget-external-notional-cap"
                  label={t('settings:dalton.budget.externalNotionalDailyCapLabel')}
                  description={t('settings:dalton.budget.externalNotionalDailyCapHint')}
                  htmlFor="dalton-budget-external-notional-cap-input"
                >
                  <Input
                    ref={externalNotionalCapInputRef}
                    id="dalton-budget-external-notional-cap-input"
                    data-testid="dalton-budget-external-notional-cap-input"
                    type="number"
                    min="0"
                    step="1"
                    placeholder={t('settings:dalton.members.limitUnlimited')}
                    value={externalNotionalCapInput}
                    onChange={(e) => {
                      setExternalNotionalCapInput(e.target.value);
                      setBudgetSaved(false);
                    }}
                    className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                  />
                </SettingRow>
                {isExplicitZeroExternalNotionalCap && (
                  <div className="px-4 pb-3">
                    <DaltonInlineNotice
                      tone="warning"
                      testId="dalton-budget-external-notional-cap-zero-warning"
                    >
                      {t(
                        selectGateAwareWarningKey(
                          gateOff,
                          'settings:dalton.budget.teamNotionalDailyCapZeroWarning',
                          'settings:dalton.budget.teamNotionalDailyCapZeroWarningGateOff',
                        ),
                      )}
                    </DaltonInlineNotice>
                  </div>
                )}
              </div>
            )}

            {showCompanyCashCap && (
              <SettingRow
                id="dalton-budget-company-unattended-cash-cap"
                label={t('settings:dalton.budget.companyUnattendedCashCapLabel')}
                description={t('settings:dalton.budget.companyUnattendedCashCapHint')}
                htmlFor="dalton-budget-company-unattended-cash-cap-input"
              >
                <Input
                  ref={companyUnattendedCashCapInputRef}
                  id="dalton-budget-company-unattended-cash-cap-input"
                  data-testid="dalton-budget-company-unattended-cash-cap-input"
                  type="number"
                  min="0"
                  step="1"
                  value={companyUnattendedCashCapInput}
                  onChange={(e) => {
                    setCompanyUnattendedCashCapInput(e.target.value);
                    setCompanyUnattendedCashCapDirty(true);
                    setBudgetSaved(false);
                    setQuotaSaved(false);
                  }}
                  className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}
          </div>
          )}

          {visibleConnectors.length > 0 && (
            <div className="space-y-2" data-testid="dalton-connector-daily-quotas-section">
              <div className="px-0.5 space-y-0.5">
                <h4 className="text-xs font-medium text-[var(--color-text-primary)]">
                  {t('settings:dalton.budget.connectorQuotasTitle')}
                </h4>
                <p className="text-xs text-[var(--color-text-secondary)]">
                  {t('settings:dalton.budget.connectorQuotasHint')}
                </p>
              </div>

              {!quotaEncryptionReady && (
                <DaltonInlineNotice
                  tone="warning"
                  testId="dalton-connector-quotas-encryption-missing"
                >
                  {t('settings:dalton.budget.errors.encryptionMissing')}
                </DaltonInlineNotice>
              )}

              {quotaQuery.data !== undefined && (
                <DeploymentStaleDraftNotice
                  groupKey={CONNECTOR_QUOTA_DRAFT_GROUP}
                  baseRevision={quotaDraftBaseRevisions[CONNECTOR_QUOTA_DRAFT_GROUP]}
                  currentRevision={quotaQuery.data.revision}
                  onDiscard={() => {
                    clearQuotaDrafts();
                    setBudgetError(null);
                  }}
                  onRebase={() => {
                    setQuotaDraftBaseRevisions({
                      [CONNECTOR_QUOTA_DRAFT_GROUP]: quotaQuery.data.revision,
                    });
                    setBudgetError(null);
                  }}
                />
              )}

              <div
                className="rounded-md border divide-y"
                style={{
                  borderColor: 'var(--color-border-muted)',
                  backgroundColor: 'var(--color-bg-elevated)',
                }}
              >
                {visibleConnectors.map((item) => {
                  const cid = item.connector_id;
                  const label = localizedConnectorLabel(item, isZh);
                  const internalVal = getQuotaInputValue(item, 'internal');
                  const externalVal = getQuotaInputValue(item, 'external');
                  const internalZero = isExplicitZeroInput(internalVal);
                  const externalZero = isExplicitZeroInput(externalVal);

                  return (
                    <div key={cid} className="divide-y" style={{ borderColor: 'var(--color-border-muted)' }}>
                      <div>
                        <SettingRow
                          id={`dalton-connector-quota-${cid}-internal`}
                          label={t('settings:dalton.budget.connectorQuotaInternalLabel', {
                            connector: label,
                          })}
                          description={
                            item.default_internal != null
                              ? t('settings:dalton.budget.connectorQuotaDefaultHint', {
                                  default: item.default_internal,
                                })
                              : t('settings:dalton.budget.connectorQuotaUnlimitedHint')
                          }
                          htmlFor={`dalton-connector-quota-${cid}-internal-input`}
                        >
                          <Input
                            ref={(el) => {
                              quotaInputRefs.current[`${cid}:internal`] = el;
                            }}
                            id={`dalton-connector-quota-${cid}-internal-input`}
                            data-testid={`dalton-connector-quota-${cid}-internal-input`}
                            type="number"
                            min="0"
                            step="1"
                            disabled={!quotaEncryptionReady || isSaving}
                            placeholder={
                              item.default_internal != null
                                ? t('settings:dalton.budget.connectorQuotaDefaultPlaceholder', {
                                    default: item.default_internal,
                                  })
                                : t('settings:dalton.members.limitUnlimited')
                            }
                            value={internalVal}
                            onChange={(e) => handleQuotaInputChange(cid, 'internal', e.target.value)}
                            className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                          />
                        </SettingRow>
                        {internalZero && (
                          <div className="px-4 pb-3">
                            <DaltonInlineNotice
                              tone="warning"
                              testId={`dalton-connector-quota-${cid}-internal-zero-warning`}
                            >
                              {t('settings:dalton.budget.connectorQuotaZeroWarning')}
                            </DaltonInlineNotice>
                          </div>
                        )}
                      </div>

                      <div>
                        <SettingRow
                          id={`dalton-connector-quota-${cid}-external`}
                          label={t('settings:dalton.budget.connectorQuotaExternalLabel', {
                            connector: label,
                          })}
                          description={
                            item.default_external != null
                              ? t('settings:dalton.budget.connectorQuotaDefaultHint', {
                                  default: item.default_external,
                                })
                              : t('settings:dalton.budget.connectorQuotaUnlimitedHint')
                          }
                          htmlFor={`dalton-connector-quota-${cid}-external-input`}
                        >
                          <Input
                            ref={(el) => {
                              quotaInputRefs.current[`${cid}:external`] = el;
                            }}
                            id={`dalton-connector-quota-${cid}-external-input`}
                            data-testid={`dalton-connector-quota-${cid}-external-input`}
                            type="number"
                            min="0"
                            step="1"
                            disabled={!quotaEncryptionReady || isSaving}
                            placeholder={
                              item.default_external != null
                                ? t('settings:dalton.budget.connectorQuotaDefaultPlaceholder', {
                                    default: item.default_external,
                                  })
                                : t('settings:dalton.members.limitUnlimited')
                            }
                            value={externalVal}
                            onChange={(e) => handleQuotaInputChange(cid, 'external', e.target.value)}
                            className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                          />
                        </SettingRow>
                        {externalZero && (
                          <div className="px-4 pb-3">
                            <DaltonInlineNotice
                              tone="warning"
                              testId={`dalton-connector-quota-${cid}-external-zero-warning`}
                            >
                              {t('settings:dalton.budget.connectorQuotaZeroWarning')}
                            </DaltonInlineNotice>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2">
            {(budgetSaved || quotaSaved) && (
              <DaltonStatusBadge
                tone="success"
                label={
                  quotaSaved
                    ? t('settings:dalton.budget.connectorQuotasSaved')
                    : t('settings:dalton.budget.saved')
                }
                testId={quotaSaved ? 'dalton-connector-quotas-saved-badge' : undefined}
              />
            )}
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 text-xs"
              disabled={isSaving}
              onClick={() => void handleSaveTeamBudget()}
              data-testid="dalton-team-budget-save"
            >
              {isSaving ? t('dalton.common.saving') : t('dalton.common.save')}
            </Button>
          </div>

          {budgetError && (
            <DaltonInlineNotice tone="error">{budgetError}</DaltonInlineNotice>
          )}
        </>
      )}
    </DaltonSettingsCard>
  );
}
