import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import {
  diffDailyCapUpdates,
  diffOptionalCapUpdates,
  isBudgetGateOff,
  isExplicitZeroInput,
  parseOptionalNonNegativeCapInput,
  resolveBudgetSaveErrorKey,
  selectGateAwareWarningKey,
} from '@/lib/dalton/budgetSettings';
import { Button } from '@/components/ui/button';
import { Disclosure } from '@/components/ui/Disclosure';
import { Input } from '@/components/ui/input';
import { Select } from '@/components/ui/select';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useLocale } from '@/hooks/useLocale';
import { useAllWorkspaces } from '@/hooks/useAllWorkspaces';
import { formatSpendUsd, formatTimestamp } from '@/lib/format';
import {
  useDaltonBudget,
  useDaltonBudgetToday,
  useDeleteDaltonTaskCap,
  useUpdateDaltonBudget,
  useUpsertDaltonTaskCap,
} from '../../hooks/useOpenClaw';
import type { DaltonBudgetSettings } from '../../utils/daltonApi';
import { SettingRow } from '@/pages/Settings/components/SettingsLayout';
import {
  DaltonActionConfirmButton,
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonKeyValueGrid,
  DaltonKeyValueList,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';

/**
 * Personal daily USD budget & per-workspace task cap settings card.
 * Scoped to the current signed-in user per `/api/v1/dalton/budget*` backend routes.
 */
export function DaltonBudgetCard() {
  const { t } = useTranslation();
  const locale = useLocale();
  const { isAdmin, isSingleUserOss } = useCallerIdentity();

  const budgetQuery = useDaltonBudget(true);
  const todayQuery = useDaltonBudgetToday(true);
  const workspacesQuery = useAllWorkspaces({ includeHome: false });
  const updateBudget = useUpdateDaltonBudget();
  const upsertCap = useUpsertDaltonTaskCap();
  const deleteCap = useDeleteDaltonTaskCap();

  const [dailyCapInput, setDailyCapInput] = useState('');
  const [notionalDailyCapInput, setNotionalDailyCapInput] = useState('');
  const [personalApiCapInput, setPersonalApiCapInput] = useState('');
  const [defaultTaskCapInput, setDefaultTaskCapInput] = useState('');
  const [unattendedCashCapInput, setUnattendedCashCapInput] = useState('');
  const [unattendedCashCapDirty, setUnattendedCashCapDirty] = useState(false);

  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState('');
  const [wsCapInput, setWsCapInput] = useState('');
  const [capError, setCapError] = useState<string | null>(null);
  const [budgetSaved, setBudgetSaved] = useState(false);
  const [budgetError, setBudgetError] = useState<string | null>(null);
  const [runsOpen, setRunsOpen] = useState(false);

  const dailyCapInputRef = useRef<HTMLInputElement>(null);
  const notionalDailyCapInputRef = useRef<HTMLInputElement>(null);
  const personalApiCapInputRef = useRef<HTMLInputElement>(null);
  const defaultTaskCapInputRef = useRef<HTMLInputElement>(null);
  const unattendedCashCapInputRef = useRef<HTMLInputElement>(null);
  const wsCapInputRef = useRef<HTMLInputElement>(null);

  const settings = budgetQuery.data;
  const today = todayQuery.data;
  const workspaces = useMemo(() => {
    const items = workspacesQuery.data?.workspaces ?? [];
    return items.filter((w) => !w.is_home);
  }, [workspacesQuery.data?.workspaces]);

  // What the inputs were last set from: the loaded budget, then each save's response.
  // A save sends only the fields that differ from it. A ref, read only when saving,
  // so setting it never re-renders.
  const baselineRef = useRef<DaltonBudgetSettings | null>(null);

  const applySettings = useCallback((loaded: DaltonBudgetSettings) => {
    baselineRef.current = loaded;
    setDailyCapInput(
      loaded.daily_cap_usd != null ? String(loaded.daily_cap_usd) : '',
    );
    setNotionalDailyCapInput(
      loaded.notional_daily_cap_usd != null ? String(loaded.notional_daily_cap_usd) : '',
    );
    setPersonalApiCapInput(
      loaded.personal_api_daily_cap_usd != null ? String(loaded.personal_api_daily_cap_usd) : '',
    );
    setDefaultTaskCapInput(
      loaded.default_task_cap_usd != null ? String(loaded.default_task_cap_usd) : '',
    );
    setUnattendedCashCapInput(
      loaded.unattended_cash_daily_cap_usd != null
        ? String(loaded.unattended_cash_daily_cap_usd)
        : '2',
    );
    setUnattendedCashCapDirty(false);
  }, []);

  useEffect(() => {
    if (settings) applySettings(settings);
  }, [settings, applySettings]);

  const cashFallbackEnabled = settings?.unattended_cash_fallback_enabled === true;

  const handleSaveBudget = async () => {
    setBudgetSaved(false);
    setBudgetError(null);
    const baseline = baselineRef.current;
    let dailyPatch: {
      daily_cap_usd?: number | null;
      notional_daily_cap_usd?: number | null;
    } = {};
    if (!isDaltonAuth) {
      const dailyParsed = parseOptionalNonNegativeCapInput(
        dailyCapInput,
        dailyCapInputRef.current?.validity?.badInput,
      );
      const notionalParsed = parseOptionalNonNegativeCapInput(
        notionalDailyCapInput,
        notionalDailyCapInputRef.current?.validity?.badInput,
      );
      if (!dailyParsed.ok || !notionalParsed.ok) {
        setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
        return;
      }
      dailyPatch = diffDailyCapUpdates(
        {
          daily_cap_usd: dailyParsed.value,
          notional_daily_cap_usd: notionalParsed.value,
        },
        baseline,
      );
    }
    let personalApiPatch: { personal_api_daily_cap_usd?: number | null } = {};
    if (isDaltonAuth) {
      const personalApiParsed = parseOptionalNonNegativeCapInput(
        personalApiCapInput,
        personalApiCapInputRef.current?.validity?.badInput,
      );
      if (!personalApiParsed.ok) {
        setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
        return;
      }
      personalApiPatch = diffOptionalCapUpdates<'personal_api_daily_cap_usd'>(
        { personal_api_daily_cap_usd: personalApiParsed.value },
        baseline,
      );
    }
    if (defaultTaskCapInputRef.current?.validity?.badInput) {
      setBudgetError(t('settings:dalton.budget.errors.invalidTaskCap'));
      return;
    }
    let parsedTaskCap: number | null = null;
    if (defaultTaskCapInput.trim() !== '') {
      const n = Number(defaultTaskCapInput.trim());
      if (!Number.isFinite(n) || n <= 0) {
        setBudgetError(t('settings:dalton.budget.errors.invalidTaskCap'));
        return;
      }
      parsedTaskCap = n;
    }
    const taskCapChanged = parsedTaskCap !== (baseline?.default_task_cap_usd ?? null);
    let parsedUnattendedCashCap: number | undefined;
    if (cashFallbackEnabled) {
      if (unattendedCashCapInputRef.current?.validity?.badInput) {
        setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
        return;
      }
      if (unattendedCashCapDirty) {
        const trimmed = unattendedCashCapInput.trim();
        if (trimmed !== '') {
          const n = Number(trimmed);
          if (!Number.isFinite(n) || n < 0) {
            setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
            return;
          }
          if (
            baseline?.unattended_cash_daily_cap_usd == null ||
            n !== baseline.unattended_cash_daily_cap_usd
          ) {
            parsedUnattendedCashCap = n;
          }
        }
      }
    }
    try {
      const saved = await updateBudget.mutateAsync({
        ...dailyPatch,
        ...personalApiPatch,
        ...(taskCapChanged ? { default_task_cap_usd: parsedTaskCap } : {}),
        ...(parsedUnattendedCashCap !== undefined
          ? { unattended_cash_daily_cap_usd: parsedUnattendedCashCap }
          : {}),
      });
      applySettings(saved);
      setBudgetSaved(true);
    } catch (err) {
      setBudgetError(t(resolveBudgetSaveErrorKey(err)));
    }
  };

  const handleUpsertCap = async () => {
    setCapError(null);
    if (!selectedWorkspaceId) {
      setCapError(t('settings:dalton.budget.errors.selectWorkspace'));
      return;
    }
    if (wsCapInputRef.current?.validity?.badInput) {
      setCapError(t('settings:dalton.budget.errors.invalidTaskCap'));
      return;
    }
    const rawCap = wsCapInput.trim();
    if (!rawCap) {
      setCapError(t('settings:dalton.budget.errors.emptyCap'));
      return;
    }
    const parsed = Number(rawCap);
    if (!Number.isFinite(parsed) || parsed <= 0) {
      setCapError(t('settings:dalton.budget.errors.invalidTaskCap'));
      return;
    }
    try {
      await upsertCap.mutateAsync({
        scopeKind: 'workspace',
        scopeId: selectedWorkspaceId,
        capUsd: parsed,
      });
      setWsCapInput('');
    } catch {
      setCapError(t('settings:dalton.budget.errors.saveFailed'));
    }
  };

  const handleDeleteCap = async (scopeId: string) => {
    setCapError(null);
    try {
      await deleteCap.mutateAsync({ scopeKind: 'workspace', scopeId });
    } catch {
      setCapError(t('settings:dalton.budget.errors.deleteFailed'));
    }
  };

  const gateOff = isBudgetGateOff(today ?? settings);
  const gateEnabled = !gateOff;
  const runs = today?.runs ?? [];
  const taskCaps = settings?.task_caps ?? [];
  const teamDefaultCap =
    settings?.team_default_daily_cap_usd ?? settings?.new_member_daily_cap_usd ?? null;
  const capCount =
    today?.cap_usd ?? settings?.daily_cap_usd ?? teamDefaultCap ?? 0;
  const teamDefaultNotionalCap =
    settings?.team_default_notional_daily_cap_usd ?? null;
  const notionalCapCount =
    today && today.notional_cap_usd !== undefined
      ? today.notional_cap_usd
      : (settings?.notional_daily_cap_usd ?? teamDefaultNotionalCap ?? null);
  const notionalCapSource =
    today && today.notional_cap_source !== undefined
      ? today.notional_cap_source
      : (settings?.notional_daily_cap_source ?? null);
  const personalApiCapCount =
    today && today.personal_api_daily_cap_usd !== undefined
      ? today.personal_api_daily_cap_usd
      : (settings?.personal_api_daily_cap_usd ?? null);
  const dailyCapPlaceholder =
    teamDefaultCap != null
      ? t('settings:dalton.budget.dailyCapPlaceholderTeam', {
          amount: formatSpendUsd(teamDefaultCap, locale),
        })
      : '—';
  const notionalCapPlaceholder =
    teamDefaultNotionalCap != null
      ? t('settings:dalton.budget.dailyCapPlaceholderTeam', {
          amount: formatSpendUsd(teamDefaultNotionalCap, locale),
        })
      : t('settings:dalton.members.limitUnlimited');
  const isExplicitZeroDailyCap = isExplicitZeroInput(dailyCapInput);
  const isExplicitZeroNotionalCap = isExplicitZeroInput(notionalDailyCapInput);
  const gateOffMessageKey = isSingleUserOss
    ? 'settings:dalton.budget.gateOffOssDesc'
    : isAdmin
      ? 'settings:dalton.budget.gateOffAdminDesc'
      : 'settings:dalton.budget.gateOffMemberDesc';

  return (
    <DaltonSettingsCard
      id="dalton-budget"
      testId="dalton-budget-card"
      title={t('settings:dalton.budget.title')}
      description={t('settings:dalton.budget.description')}
      layout="padded"
      bodyClassName="space-y-5"
      action={
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {today && (
            <DaltonStatusBadge
              dot
              tone={gateEnabled ? 'success' : 'warning'}
              label={
                gateEnabled
                  ? t('settings:dalton.budget.gateOnLabel')
                  : isSingleUserOss
                    ? t('settings:dalton.budget.gateOffOssLabel')
                    : t('settings:dalton.budget.gateOffLabel')
              }
            />
          )}
          <DaltonRefreshButton
            busy={budgetQuery.isFetching || todayQuery.isFetching}
            onClick={() => {
              void budgetQuery.refetch();
              void todayQuery.refetch();
            }}
          />
        </div>
      }
    >
      {budgetQuery.isLoading && todayQuery.isLoading ? (
        <DaltonLoadingRow label={t('dalton:common.loading')} />
      ) : budgetQuery.isError ? (
        <DaltonInlineNotice tone="error">{t('dalton:common.loadFailed')}</DaltonInlineNotice>
      ) : (
        <>
          <DaltonKeyValueGrid
            columns={isDaltonAuth ? 3 : 2}
            items={[
              {
                testId: 'dalton-budget-cash-today',
                label: t('settings:dalton.budget.todayCashLabel'),
                value: `${formatSpendUsd(today?.spent_usd ?? 0, locale)} / ${formatSpendUsd(capCount, locale)}`,
                hint: t('settings:dalton.budget.todayCashNote'),
              },
              {
                testId: 'dalton-budget-sub-today',
                label: t('settings:dalton.budget.todaySubEquivLabel'),
                value: `${formatSpendUsd(today?.subscription_notional_usd ?? 0, locale)} / ${
                  notionalCapCount != null
                    ? formatSpendUsd(notionalCapCount, locale)
                    : t('settings:dalton.members.limitUnlimited')
                }`,
                hint:
                  notionalCapCount != null && notionalCapSource === 'team_default'
                    ? t('settings:dalton.budget.dailyCapPlaceholderTeam', {
                        amount: formatSpendUsd(notionalCapCount, locale),
                      })
                    : undefined,
              },
              ...(isDaltonAuth
                ? [
                    {
                      testId: 'dalton-budget-personal-api-today',
                      label: t('settings:dalton.budget.personalApiTodayLabel'),
                      value: `${formatSpendUsd(today?.personal_api_spent_usd ?? 0, locale)} / ${
                        personalApiCapCount != null
                          ? formatSpendUsd(personalApiCapCount, locale)
                          : t('settings:dalton.members.limitUnlimited')
                      }`,
                      hint: today?.personal_api_has_unpriced
                        ? t('settings:dalton.budget.personalUnpricedNote')
                        : undefined,
                    },
                  ]
                : []),
            ]}
          />

          {today && !gateEnabled && (
            <DaltonInlineNotice tone="warning" testId="dalton-budget-gate-off">
              {t(gateOffMessageKey)}
            </DaltonInlineNotice>
          )}

          <div
            className="rounded-md border divide-y"
            style={{
              borderColor: 'var(--color-border-muted)',
              backgroundColor: 'var(--color-bg-elevated)',
            }}
          >
            {isDaltonAuth ? (
              <div
                className="px-4 py-3 text-xs"
                style={{ color: 'var(--color-text-secondary)' }}
                data-testid="dalton-budget-managed-by-admin"
              >
                {t('settings:dalton.budget.managedByAdminHint')}
              </div>
            ) : (
              <>
                <div>
                  <SettingRow
                    id="dalton-budget-daily-cap"
                    label={t('settings:dalton.budget.dailyCapLabel')}
                    description={t('settings:dalton.budget.dailyCapHint')}
                    htmlFor="dalton-budget-daily-cap-input"
                  >
                    <Input
                      ref={dailyCapInputRef}
                      id="dalton-budget-daily-cap-input"
                      type="number"
                      min="0"
                      step="0.5"
                      placeholder={dailyCapPlaceholder}
                      value={dailyCapInput}
                      onChange={(e) => {
                        setDailyCapInput(e.target.value);
                        setBudgetSaved(false);
                      }}
                      className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                    />
                  </SettingRow>
                  {isExplicitZeroDailyCap && (
                    <div className="px-4 pb-3">
                      <DaltonInlineNotice tone="warning" testId="dalton-budget-daily-cap-zero-warning">
                        {t(
                          selectGateAwareWarningKey(
                            gateOff,
                            'settings:dalton.budget.dailyCapZeroWarning',
                            'settings:dalton.budget.dailyCapZeroWarningGateOff',
                          ),
                        )}
                      </DaltonInlineNotice>
                    </div>
                  )}
                </div>

                <div>
                  <SettingRow
                    id="dalton-budget-notional-cap"
                    label={t('settings:dalton.members.subDailyCapLabel')}
                    description={t('settings:dalton.budget.subDailyCapHint')}
                    htmlFor="dalton-budget-notional-cap-input"
                  >
                    <Input
                      ref={notionalDailyCapInputRef}
                      id="dalton-budget-notional-cap-input"
                      data-testid="dalton-budget-notional-cap-input"
                      type="number"
                      min="0"
                      step="0.5"
                      placeholder={notionalCapPlaceholder}
                      value={notionalDailyCapInput}
                      onChange={(e) => {
                        setNotionalDailyCapInput(e.target.value);
                        setBudgetSaved(false);
                      }}
                      className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                    />
                  </SettingRow>
                  {isExplicitZeroNotionalCap && (
                    <div className="px-4 pb-3">
                      <DaltonInlineNotice
                        tone="warning"
                        testId="dalton-budget-notional-cap-zero-warning"
                      >
                        {t(
                          selectGateAwareWarningKey(
                            gateOff,
                            'settings:dalton.budget.subDailyCapZeroWarning',
                            'settings:dalton.budget.subDailyCapZeroWarningGateOff',
                          ),
                        )}
                      </DaltonInlineNotice>
                    </div>
                  )}
                </div>
              </>
            )}

            {isDaltonAuth && (
              <SettingRow
                id="dalton-budget-personal-api-cap"
                label={t('settings:dalton.budget.personalApiCapLabel')}
                description={t('settings:dalton.budget.personalApiCapHint')}
                htmlFor="dalton-budget-personal-api-cap-input"
              >
                <Input
                  ref={personalApiCapInputRef}
                  id="dalton-budget-personal-api-cap-input"
                  data-testid="dalton-budget-personal-api-cap-input"
                  type="number"
                  min="0"
                  step="0.5"
                  placeholder={t('settings:dalton.members.limitUnlimited')}
                  value={personalApiCapInput}
                  onChange={(e) => {
                    setPersonalApiCapInput(e.target.value);
                    setBudgetSaved(false);
                  }}
                  className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}

            <SettingRow
              id="dalton-budget-task-cap"
              label={t('settings:dalton.budget.defaultTaskCapLabel')}
              description={t('settings:dalton.budget.defaultTaskCapHint')}
              htmlFor="dalton-budget-task-cap-input"
            >
              <Input
                ref={defaultTaskCapInputRef}
                id="dalton-budget-task-cap-input"
                type="number"
                min="0"
                step="0.5"
                placeholder="—"
                value={defaultTaskCapInput}
                onChange={(e) => {
                  setDefaultTaskCapInput(e.target.value);
                  setBudgetSaved(false);
                }}
                className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
              />
            </SettingRow>

            {cashFallbackEnabled && (
              <SettingRow
                id="dalton-budget-unattended-cash-cap"
                label={t('settings:dalton.budget.unattendedCashCapLabel')}
                description={t('settings:dalton.budget.unattendedCashCapHint')}
                htmlFor="dalton-budget-unattended-cash-cap-input"
              >
                <Input
                  ref={unattendedCashCapInputRef}
                  id="dalton-budget-unattended-cash-cap-input"
                  data-testid="dalton-budget-unattended-cash-cap-input"
                  type="number"
                  min="0"
                  step="0.5"
                  value={unattendedCashCapInput}
                  onChange={(e) => {
                    setUnattendedCashCapInput(e.target.value);
                    setUnattendedCashCapDirty(true);
                    setBudgetSaved(false);
                  }}
                  className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              {t('settings:dalton.budget.byokCashNote')}
            </p>
            <div className="flex items-center gap-2">
              {budgetSaved && (
                <DaltonStatusBadge tone="success" label={t('settings:dalton.budget.saved')} />
              )}
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-8 text-xs"
                disabled={updateBudget.isPending}
                onClick={() => void handleSaveBudget()}
                data-testid="dalton-budget-save"
              >
                {updateBudget.isPending ? t('dalton:common.saving') : t('dalton:common.save')}
              </Button>
            </div>
          </div>

          {budgetError && (
            <DaltonInlineNotice tone="error">{budgetError}</DaltonInlineNotice>
          )}

          {/* Per-workspace task cap overrides using workspace dropdown */}
          <div className="space-y-2.5 pt-2 border-t" style={{ borderColor: 'var(--color-border-muted)' }}>
            <div>
              <h4 className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                {t('settings:dalton.budget.workspaceCapsTitle')}
              </h4>
              <p className="text-xs mt-0.5" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('settings:dalton.budget.workspaceCapsDesc')}
              </p>
            </div>

            {workspaces.length === 0 ? (
              <DaltonInlineNotice tone="info">
                {t('settings:dalton.budget.noWorkspacesAvailable')}
              </DaltonInlineNotice>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  value={selectedWorkspaceId}
                  onChange={(e) => setSelectedWorkspaceId(e.target.value)}
                  aria-label={t('settings:dalton.budget.workspaceSelectPlaceholder')}
                  data-testid="dalton-budget-workspace-select"
                  className="w-full md:w-56 md:[&>select]:h-8 text-xs"
                >
                  <option value="">{t('settings:dalton.budget.workspaceSelectPlaceholder')}</option>
                  {workspaces.map((ws) => (
                    <option key={ws.workspace_id} value={ws.workspace_id}>
                      {ws.name}
                    </option>
                  ))}
                </Select>

                <Input
                  ref={wsCapInputRef}
                  type="number"
                  min="0"
                  step="0.5"
                  placeholder={t('settings:dalton.budget.workspaceCapPlaceholder')}
                  value={wsCapInput}
                  onChange={(e) => setWsCapInput(e.target.value)}
                  data-testid="dalton-budget-workspace-cap-input"
                  className="h-9 md:h-8 w-full md:w-44 text-xs tabular-nums"
                />

                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-8 text-xs"
                  disabled={upsertCap.isPending}
                  onClick={() => void handleUpsertCap()}
                  data-testid="dalton-budget-workspace-cap-save"
                >
                  {t('settings:dalton.budget.addOrUpdateCap')}
                </Button>
              </div>
            )}

            {capError && <DaltonInlineNotice tone="error">{capError}</DaltonInlineNotice>}

            {taskCaps.length > 0 && (
              <DaltonKeyValueList>
                {taskCaps.map((cap) => {
                  const matchedWs = workspaces.find((w) => w.workspace_id === cap.scope_id);
                  const displayName = cap.scope_name || matchedWs?.name || cap.scope_id;
                  return (
                    <DaltonItemRow
                      key={`${cap.scope_kind}:${cap.scope_id}`}
                      title={displayName}
                      trailing={
                        <div className="flex flex-wrap items-center gap-2">
                          <span
                            className="text-xs font-medium tabular-nums"
                            style={{ color: 'var(--color-text-secondary)' }}
                          >
                            {t('settings:dalton.budget.capUnit', { amount: cap.cap_usd.toFixed(2) })}
                          </span>
                          <DaltonActionConfirmButton
                            label={t('settings:dalton.budget.removeCapLabel')}
                            confirmTitle={t('settings:dalton.budget.removeCapTitle')}
                            confirmMessage={t('settings:dalton.budget.removeCapConfirm', {
                              name: displayName,
                            })}
                            confirmLabel={t('dalton:common.delete')}
                            busy={deleteCap.isPending}
                            onConfirm={() => handleDeleteCap(cap.scope_id)}
                            testId={`dalton-budget-cap-delete-${cap.scope_id}`}
                          />
                        </div>
                      }
                    />
                  );
                })}
              </DaltonKeyValueList>
            )}
          </div>

          {/* Collapsible today spend ledger */}
          <div className="pt-2 border-t" style={{ borderColor: 'var(--color-border-muted)' }}>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-8 px-1.5 text-xs gap-1"
              onClick={() => setRunsOpen((v) => !v)}
              data-testid="dalton-budget-runs-toggle"
            >
              <ChevronDown
                className={`h-3.5 w-3.5 transition-transform ${runsOpen ? 'rotate-180' : ''}`}
              />
              <span>{t('settings:dalton.budget.runsTitle', { count: runs.length })}</span>
            </Button>

            <Disclosure open={runsOpen}>
              <div className="mt-2">
                <DaltonKeyValueList
                  isEmpty={runs.length === 0}
                  empty={t('settings:dalton.budget.runsEmpty')}
                >
                  {runs.map((run) => {
                    const matchedWs = workspaces.find((w) => w.workspace_id === run.workspace_id);
                    const statusLabel =
                      run.state === 'open'
                        ? t('settings:dalton.budget.statusActive')
                        : run.state === 'released'
                          ? t('settings:dalton.budget.statusRolledBack')
                          : t('settings:dalton.budget.statusFinalized');
                    const statusTone =
                      run.state === 'open'
                        ? 'accent'
                        : run.state === 'settled'
                          ? 'success'
                          : 'neutral';
                    return (
                      <DaltonItemRow
                        key={run.run_ref}
                        title={
                          <span className="text-xs font-mono">
                            {matchedWs?.name ?? run.run_ref.slice(0, 12)}
                          </span>
                        }
                        meta={formatTimestamp(run.created_at, locale)}
                        trailing={
                          <div className="flex items-center gap-2">
                            <DaltonStatusBadge tone={statusTone} label={statusLabel} />
                            <span className="text-xs tabular-nums font-medium">
                              {formatSpendUsd(run.charge_usd, locale)}
                            </span>
                          </div>
                        }
                      />
                    );
                  })}
                </DaltonKeyValueList>
              </div>
            </Disclosure>
          </div>
        </>
      )}
    </DaltonSettingsCard>
  );
}
