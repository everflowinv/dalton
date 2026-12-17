import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  canShowDaltonTeamBudgetCard,
  diffOptionalCapUpdates,
  isBudgetGateOff,
  isExplicitZeroInput,
  parseOptionalNonNegativeCapInput,
  resolveBudgetSaveErrorKey,
  selectGateAwareWarningKey,
} from '@/lib/dalton/budgetSettings';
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
  const allowed = canShowDaltonTeamBudgetCard(ctx);

  const budgetQuery = useDaltonBudget(allowed);
  const updateBudget = useUpdateDaltonBudget();

  const [companyUnattendedCashCapInput, setCompanyUnattendedCashCapInput] = useState('');
  const [companyUnattendedCashCapDirty, setCompanyUnattendedCashCapDirty] = useState(false);
  const [newMemberCapInput, setNewMemberCapInput] = useState('');
  const [internalNotionalCapInput, setInternalNotionalCapInput] = useState('');
  const [externalNotionalCapInput, setExternalNotionalCapInput] = useState('');
  const [budgetSaved, setBudgetSaved] = useState(false);
  const [budgetError, setBudgetError] = useState<string | null>(null);

  const newMemberCapInputRef = useRef<HTMLInputElement>(null);
  const internalNotionalCapInputRef = useRef<HTMLInputElement>(null);
  const externalNotionalCapInputRef = useRef<HTMLInputElement>(null);
  const companyUnattendedCashCapInputRef = useRef<HTMLInputElement>(null);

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

  useEffect(() => {
    if (settings) applySettings(settings);
  }, [settings, applySettings]);

  const cashFallbackEnabled = settings?.unattended_cash_fallback_enabled === true;
  const showCompanyCashCap =
    cashFallbackEnabled &&
    (allowed || settings?.company_unattended_cash_daily_cap_usd !== undefined);
  // The backend returns the team values to admins only.
  const showNewMemberCap = settings?.new_member_daily_cap_usd !== undefined;
  const showInternalNotionalCap = settings?.internal_notional_daily_cap_usd !== undefined;
  const showExternalNotionalCap = settings?.external_notional_daily_cap_usd !== undefined;
  const isExplicitZeroNewMemberCap = isExplicitZeroInput(newMemberCapInput);
  const isExplicitZeroInternalNotionalCap = isExplicitZeroInput(internalNotionalCapInput);
  const isExplicitZeroExternalNotionalCap = isExplicitZeroInput(externalNotionalCapInput);
  const gateOff = isBudgetGateOff(settings);

  if (!allowed) return null;
  if (
    !budgetQuery.isLoading &&
    !budgetQuery.isError &&
    !showCompanyCashCap &&
    !showNewMemberCap &&
    !showInternalNotionalCap &&
    !showExternalNotionalCap
  ) {
    return null;
  }

  const handleSaveTeamBudget = async () => {
    setBudgetSaved(false);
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

    try {
      const saved = await updateBudget.mutateAsync({
        ...(parsedCompanyUnattendedCashCap !== undefined
          ? { company_unattended_cash_daily_cap_usd: parsedCompanyUnattendedCashCap }
          : {}),
        ...optionalPatch,
      });
      applySettings(saved);
      setBudgetSaved(true);
    } catch (err) {
      setBudgetError(t(resolveBudgetSaveErrorKey(err)));
    }
  };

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
          busy={budgetQuery.isFetching}
          onClick={() => {
            void budgetQuery.refetch();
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
                  }}
                  className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-end gap-2">
            {budgetSaved && (
              <DaltonStatusBadge tone="success" label={t('settings:dalton.budget.saved')} />
            )}
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 text-xs"
              disabled={updateBudget.isPending}
              onClick={() => void handleSaveTeamBudget()}
              data-testid="dalton-team-budget-save"
            >
              {updateBudget.isPending ? t('dalton.common.saving') : t('dalton.common.save')}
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
