import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  canShowDaltonTeamBudgetCard,
  canShowDaltonTeamBudgetInMembers,
  canShowDaltonTeamBudgetInPersonal,
  teamBudgetSection,
} from '@/lib/dalton/budgetSettings';
import { formatSpendUsd } from '@/lib/format';
import { searchableSettings } from '../../../sections';
import type { DaltonBudgetSettings, DaltonBudgetToday } from '../../../utils/daltonApi';
import type { DaltonSettingVisibilityContext } from '../DaltonCosSharingCard';
import { DaltonBudgetCard } from '../DaltonBudgetCard';
import { DaltonTeamBudgetCard } from '../DaltonTeamBudgetCard';

const h = vi.hoisted(() => ({
  isDaltonAuth: true,
  isAdmin: true,
  isSingleUserOss: false,
  budgetGateEnabled: true,
  todayOverride: undefined as DaltonBudgetToday | null | undefined,
  mutateAsync: vi.fn(async (_payload: unknown): Promise<unknown> => ({})),
  budgetData: {
    daily_cap_usd: 100,
    team_default_daily_cap_usd: 40,
    default_task_cap_usd: null,
    unattended_cash_daily_cap_usd: 2,
    company_unattended_cash_daily_cap_usd: 10,
    new_member_daily_cap_usd: 40,
    unattended_cash_fallback_enabled: true,
    timezone: 'Asia/Shanghai',
    configured: true,
    task_caps: [],
  } as DaltonBudgetSettings,
}));

vi.mock('@/config/daltonAuth', () => ({
  get isDaltonAuth() {
    return h.isDaltonAuth;
  },
  isDaltonLocalAuth: false,
  get isDaltonSupabaseAuth() {
    return h.isDaltonAuth;
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}));

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    isAdmin: h.isAdmin,
    isSingleUserOss: h.isSingleUserOss,
  }),
}));

vi.mock('@/hooks/useAllWorkspaces', () => ({
  useAllWorkspaces: () => ({
    data: { workspaces: [] },
  }),
}));

vi.mock('../../../hooks/useOpenClaw', () => ({
  useDaltonBudget: () => ({
    data: h.budgetData,
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useDaltonBudgetToday: () => ({
    data:
      h.todayOverride === null
        ? undefined
        : (h.todayOverride ?? {
            day: '2026-12-01',
            cap_usd: h.budgetData.daily_cap_usd ?? h.budgetData.team_default_daily_cap_usd ?? 0,
            spent_usd: 0.06,
            subscription_notional_usd: 1.5,
            notional_cap_usd:
              h.budgetData.notional_daily_cap_usd ??
              h.budgetData.team_default_notional_daily_cap_usd ??
              null,
            notional_cap_source: h.budgetData.notional_daily_cap_source ?? null,
            budget_gate_enabled: h.budgetGateEnabled,
            runs: [],
          }),
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useUpdateDaltonBudget: () => ({
    // Echo the saved fields back as the server's PUT response does.
    mutateAsync: async (payload: unknown) => {
      await h.mutateAsync(payload);
      return { ...h.budgetData, ...(payload as object) };
    },
    isPending: false,
  }),
  useUpsertDaltonTaskCap: () => ({
    mutateAsync: vi.fn(async () => ({})),
    isPending: false,
  }),
  useDeleteDaltonTaskCap: () => ({
    mutateAsync: vi.fn(async () => ({ deleted: true })),
    isPending: false,
  }),
}));

function renderPersonalCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DaltonBudgetCard />
    </QueryClientProvider>,
  );
}

function renderTeamCard(ctx: DaltonSettingVisibilityContext | null, cardId?: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DaltonTeamBudgetCard ctx={ctx} cardId={cardId} />
    </QueryClientProvider>,
  );
}

function setBadNumberInput(input: HTMLInputElement, badInput: boolean) {
  Object.defineProperty(input, 'validity', {
    configurable: true,
    value: { badInput },
  });
}

describe('DaltonBudgetCard personal budget controls', () => {
  beforeEach(() => {
    h.isDaltonAuth = false;
    h.isAdmin = true;
    h.isSingleUserOss = true;
    h.budgetGateEnabled = true;
    h.todayOverride = undefined;
    h.mutateAsync.mockClear();
    h.budgetData = {
      daily_cap_usd: 100,
      notional_daily_cap_usd: null,
      team_default_daily_cap_usd: 40,
      admission_floor_usd: 0.25,
      default_task_cap_usd: null,
      unattended_cash_daily_cap_usd: 2,
      company_unattended_cash_daily_cap_usd: 10,
      new_member_daily_cap_usd: 40,
      unattended_cash_fallback_enabled: true,
      timezone: 'Asia/Shanghai',
      configured: true,
      task_caps: [],
    };
  });

  it('displays spent / cap for cash and subscription notional (unlimited vs capped) in top summary', () => {
    const first = renderPersonalCard();
    expect(screen.getByTestId('dalton-budget-cash-today')).toHaveTextContent(
      `${formatSpendUsd(0.06, 'zh-CN')} / ${formatSpendUsd(100, 'zh-CN')}`,
    );
    expect(screen.getByTestId('dalton-budget-sub-today')).toHaveTextContent(
      `${formatSpendUsd(1.5, 'zh-CN')} / settings:dalton.members.limitUnlimited`,
    );
    first.unmount();

    h.budgetData = { ...h.budgetData, notional_daily_cap_usd: 50, notional_daily_cap_source: 'personal' };
    const second = renderPersonalCard();
    expect(screen.getByTestId('dalton-budget-sub-today')).toHaveTextContent(
      `${formatSpendUsd(1.5, 'zh-CN')} / ${formatSpendUsd(50, 'zh-CN')}`,
    );
    expect(screen.getByTestId('dalton-budget-sub-today')).not.toHaveTextContent(
      'dailyCapPlaceholderTeam',
    );
    second.unmount();

    // When effective notional cap comes from team default, show the team-default hint.
    h.budgetData = {
      ...h.budgetData,
      notional_daily_cap_usd: null,
      team_default_notional_daily_cap_usd: 200,
      notional_daily_cap_source: 'team_default',
    };
    renderPersonalCard();
    const subSummary = screen.getByTestId('dalton-budget-sub-today');
    expect(subSummary).toHaveTextContent(
      `${formatSpendUsd(1.5, 'zh-CN')} / ${formatSpendUsd(200, 'zh-CN')}`,
    );
    expect(subSummary).toHaveTextContent('dailyCapPlaceholderTeam');
    expect(subSummary).toHaveTextContent(formatSpendUsd(200, 'zh-CN'));
  });

  it('prefers /budget/today caps (including explicit null and sub-cent amounts) and falls back to /budget when today is unloaded', () => {
    h.budgetData = {
      ...h.budgetData,
      daily_cap_usd: 100,
      notional_daily_cap_usd: 60,
    };
    h.todayOverride = {
      day: '2026-12-01',
      cap_usd: 0.005,
      settled_usd: 0.004,
      open_reserved_usd: 0,
      expired_conservative_usd: 0,
      unreserved_usage_usd: 0,
      spent_usd: 0.004,
      remaining_usd: 0.001,
      subscription_notional_usd: 0.002,
      notional_cap_usd: null,
      budget_gate_enabled: true,
      runs: [],
    };
    const first = renderPersonalCard();
    const subCent = formatSpendUsd(0.005, 'zh-CN');
    expect(subCent).toContain('<');
    expect(screen.getByTestId('dalton-budget-cash-today')).toHaveTextContent(
      `${subCent} / ${subCent}`,
    );
    expect(screen.getByTestId('dalton-budget-sub-today')).toHaveTextContent(
      `${subCent} / settings:dalton.members.limitUnlimited`,
    );
    first.unmount();

    // When /budget/today has not returned yet, fall back to /budget caps
    h.todayOverride = null;
    renderPersonalCard();
    expect(screen.getByTestId('dalton-budget-cash-today')).toHaveTextContent(
      `${formatSpendUsd(0, 'zh-CN')} / ${formatSpendUsd(100, 'zh-CN')}`,
    );
    expect(screen.getByTestId('dalton-budget-sub-today')).toHaveTextContent(
      `${formatSpendUsd(0, 'zh-CN')} / ${formatSpendUsd(60, 'zh-CN')}`,
    );
  });

  it('hides daily cap inputs in multi-user mode, shows admin hint, and omits daily caps on save', async () => {
    h.isDaltonAuth = true;
    h.isSingleUserOss = false;
    h.budgetData = {
      ...h.budgetData,
      daily_cap_usd: 25,
      notional_daily_cap_usd: 60,
    };
    renderPersonalCard();

    expect(document.getElementById('dalton-budget-daily-cap-input')).toBeNull();
    expect(screen.queryByTestId('dalton-budget-notional-cap-input')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-budget-managed-by-admin')).toHaveTextContent(
      'settings:dalton.budget.managedByAdminHint',
    );
    expect(screen.getByTestId('dalton-budget-cash-today')).toHaveTextContent(
      `${formatSpendUsd(0.06, 'zh-CN')} / ${formatSpendUsd(25, 'zh-CN')}`,
    );
    expect(screen.getByTestId('dalton-budget-sub-today')).toHaveTextContent(
      `${formatSpendUsd(1.5, 'zh-CN')} / ${formatSpendUsd(60, 'zh-CN')}`,
    );

    fireEvent.change(document.getElementById('dalton-budget-task-cap-input') as HTMLInputElement, {
      target: { value: '5' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        default_task_cap_usd: 5,
      });
    });
    const payload = h.mutateAsync.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).not.toHaveProperty('daily_cap_usd');
    expect(payload).not.toHaveProperty('notional_daily_cap_usd');
  });

  it('edits and clears notional_daily_cap_usd in single-user OSS mode with zero warning', async () => {
    h.budgetData = {
      ...h.budgetData,
      notional_daily_cap_usd: 30,
    };
    const { unmount } = renderPersonalCard();

    const subInput = screen.getByTestId('dalton-budget-notional-cap-input') as HTMLInputElement;
    expect(subInput).toHaveValue(30);

    fireEvent.change(subInput, { target: { value: '0' } });
    expect(screen.getByTestId('dalton-budget-notional-cap-zero-warning')).toHaveTextContent(
      /^settings:dalton\.budget\.subDailyCapZeroWarning$/,
    );

    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({ notional_daily_cap_usd: 0 });
    });

    fireEvent.change(subInput, { target: { value: '' } });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenLastCalledWith({ notional_daily_cap_usd: null });
    });
    unmount();

    h.budgetGateEnabled = false;
    renderPersonalCard();
    fireEvent.change(screen.getByTestId('dalton-budget-notional-cap-input'), {
      target: { value: '0' },
    });
    expect(screen.getByTestId('dalton-budget-notional-cap-zero-warning')).toHaveTextContent(
      'settings:dalton.budget.subDailyCapZeroWarningGateOff',
    );
  });

  it('loads empty personal daily cap as empty input with team default placeholder', () => {
    h.budgetData = {
      ...h.budgetData,
      daily_cap_usd: null,
      team_default_daily_cap_usd: 40,
    };
    renderPersonalCard();

    const input = document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement;
    expect(input).toHaveValue(null);
    expect(input.value).toBe('');
    expect(input.placeholder).toContain('dailyCapPlaceholderTeam');
    expect(input.placeholder).toContain(formatSpendUsd(40, 'zh-CN'));
    expect(
      screen.queryByTestId('dalton-budget-daily-cap-zero-warning'),
    ).not.toBeInTheDocument();
  });

  it('clears personal daily cap to null when emptied and saved', async () => {
    renderPersonalCard();

    const input = document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement;
    expect(input).toHaveValue(100);

    fireEvent.change(input, { target: { value: '' } });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({ daily_cap_usd: null });
    });
    expect(input.value).toBe('');
  });

  it('rejects incomplete badInput number entry instead of submitting null', async () => {
    renderPersonalCard();

    const input = document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement;
    setBadNumberInput(input, true);
    fireEvent.change(input, { target: { value: '' } });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    expect(
      await screen.findByText('settings:dalton.budget.errors.invalidCap'),
    ).toBeInTheDocument();
    expect(h.mutateAsync).not.toHaveBeenCalled();
  });

  it('shows inline warning when user enters 0 (gate on vs gate off) and saves 0 without confirm dialog', async () => {
    h.budgetData = {
      ...h.budgetData,
      daily_cap_usd: null,
    };
    const { unmount } = renderPersonalCard();

    const input = document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '0' } });

    expect(screen.getByTestId('dalton-budget-daily-cap-zero-warning')).toHaveTextContent(
      /^settings:dalton\.budget\.dailyCapZeroWarning$/,
    );

    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({ daily_cap_usd: 0 });
    });
    unmount();

    // When the gate is off, the zero warning notes that enforcement is currently tracking-only.
    h.budgetGateEnabled = false;
    renderPersonalCard();
    fireEvent.change(document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement, {
      target: { value: '0' },
    });
    expect(screen.getByTestId('dalton-budget-daily-cap-zero-warning')).toHaveTextContent(
      'settings:dalton.budget.dailyCapZeroWarningGateOff',
    );
  });

  it('does not render or submit team budget fields on the personal card even for admins', async () => {
    renderPersonalCard();

    expect(
      screen.queryByTestId('dalton-budget-company-unattended-cash-cap-input'),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId('dalton-budget-new-member-cap-input'),
    ).not.toBeInTheDocument();

    fireEvent.change(document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement, {
      target: { value: '80' },
    });
    fireEvent.change(screen.getByTestId('dalton-budget-unattended-cash-cap-input'), {
      target: { value: '3.5' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 80,
        unattended_cash_daily_cap_usd: 3.5,
      });
    });
    const payload = h.mutateAsync.mock.calls[0][0] as Record<string, unknown>;
    expect(payload).not.toHaveProperty('company_unattended_cash_daily_cap_usd');
    expect(payload).not.toHaveProperty('new_member_daily_cap_usd');
  });

  it('hides personal cash fallback cap when switch is disabled and sends empty payload when unchanged', async () => {
    h.budgetData = {
      ...h.budgetData,
      unattended_cash_fallback_enabled: false,
    };
    renderPersonalCard();

    expect(
      screen.queryByTestId('dalton-budget-unattended-cash-cap-input'),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({});
    });
  });

  it('maps structured 400 and 422 error codes to localized copy instead of raw server strings', async () => {
    h.mutateAsync
      .mockRejectedValueOnce({
        response: {
          status: 400,
          data: { detail: { code: 'invalid_budget_value', message: 'raw python ValueError' } },
        },
      })
      .mockRejectedValueOnce({
        response: {
          status: 422,
          data: { detail: { code: 'budget_cap_too_small', message: 'raw too small' } },
        },
      })
      .mockRejectedValueOnce({
        response: {
          status: 422,
          data: { detail: { code: 'budget_cap_too_large', message: 'raw too large' } },
        },
      });
    renderPersonalCard();

    fireEvent.change(document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement, {
      target: { value: '80' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    expect(
      await screen.findByText('settings:dalton.budget.errors.invalidCap'),
    ).toBeInTheDocument();
    expect(screen.queryByText('raw python ValueError')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    expect(
      await screen.findByText('settings:dalton.budget.errors.capTooSmall'),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    expect(
      await screen.findByText('settings:dalton.budget.errors.capTooLarge'),
    ).toBeInTheDocument();
  });

  it('shows admin, single-user OSS, and member gate-off notice copy', () => {
    h.budgetGateEnabled = false;
    h.isAdmin = true;
    h.isSingleUserOss = false;
    const first = renderPersonalCard();
    expect(screen.getByTestId('dalton-budget-gate-off')).toHaveTextContent(
      'settings:dalton.budget.gateOffAdminDesc',
    );
    first.unmount();

    h.isSingleUserOss = true;
    const second = renderPersonalCard();
    expect(screen.getByTestId('dalton-budget-gate-off')).toHaveTextContent(
      'settings:dalton.budget.gateOffOssDesc',
    );
    second.unmount();

    h.isSingleUserOss = false;
    h.isAdmin = false;
    renderPersonalCard();
    expect(screen.getByTestId('dalton-budget-gate-off')).toHaveTextContent(
      'settings:dalton.budget.gateOffMemberDesc',
    );
  });
});

describe('DaltonTeamBudgetCard team budget controls and visibility', () => {
  const adminCtx: DaltonSettingVisibilityContext = {
    callerTier: 'admin',
    isSingleUserOss: false,
  };
  const internalCtx: DaltonSettingVisibilityContext = {
    callerTier: 'internal',
    isSingleUserOss: false,
  };
  const ossOwnerCtx: DaltonSettingVisibilityContext = {
    callerTier: 'admin',
    isSingleUserOss: true,
  };
  const ossUnresolvedCtx: DaltonSettingVisibilityContext = {
    callerTier: null,
    isSingleUserOss: false,
  };

  beforeEach(() => {
    h.isDaltonAuth = true;
    h.isAdmin = true;
    h.isSingleUserOss = false;
    h.mutateAsync.mockClear();
    h.budgetData = {
      daily_cap_usd: 100,
      team_default_daily_cap_usd: 100,
      default_task_cap_usd: null,
      unattended_cash_daily_cap_usd: 2,
      company_unattended_cash_daily_cap_usd: 10,
      new_member_daily_cap_usd: 100,
      internal_notional_daily_cap_usd: null,
      external_notional_daily_cap_usd: 200,
      unattended_cash_fallback_enabled: true,
      timezone: 'Asia/Shanghai',
      configured: true,
      task_caps: [],
    };
  });

  it('renders team fields for multi-user admins via ctx and saves only modified team fields', async () => {
    renderTeamCard(adminCtx);

    const newMemberInput = screen.getByTestId('dalton-budget-new-member-cap-input');
    const companyInput = screen.getByTestId('dalton-budget-company-unattended-cash-cap-input');
    expect(newMemberInput).toHaveValue(100);
    expect(companyInput).toHaveValue(10);

    fireEvent.change(newMemberInput, { target: { value: '50' } });
    fireEvent.change(companyInput, { target: { value: '15' } });
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        company_unattended_cash_daily_cap_usd: 15,
        new_member_daily_cap_usd: 50,
      });
    });

    // A second save without further edits compares against the previous response.
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledTimes(2);
    });
    expect(h.mutateAsync).toHaveBeenLastCalledWith({});
  });

  it('warns when new member default is set to 0 (gate on vs gate off) and rejects badInput instead of submitting null', async () => {
    h.budgetData = { ...h.budgetData, budget_gate_enabled: true };
    const first = renderTeamCard(adminCtx);

    const newMemberInput = screen.getByTestId(
      'dalton-budget-new-member-cap-input',
    ) as HTMLInputElement;
    fireEvent.change(newMemberInput, { target: { value: '0' } });
    expect(
      screen.getByTestId('dalton-budget-new-member-cap-zero-warning'),
    ).toHaveTextContent(/^settings:dalton\.budget\.newMemberDailyCapZeroWarning$/);

    // Incomplete number input (badInput=true, value='') must not submit null.
    setBadNumberInput(newMemberInput, true);
    fireEvent.change(newMemberInput, { target: { value: '' } });
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));

    expect(
      await screen.findByText('settings:dalton.budget.errors.invalidCap'),
    ).toBeInTheDocument();
    expect(h.mutateAsync).not.toHaveBeenCalled();

    // Bad input on company cash cap also blocks submit.
    setBadNumberInput(newMemberInput, false);
    const companyInput = screen.getByTestId(
      'dalton-budget-company-unattended-cash-cap-input',
    ) as HTMLInputElement;
    setBadNumberInput(companyInput, true);
    fireEvent.change(companyInput, { target: { value: '' } });
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));
    expect(h.mutateAsync).not.toHaveBeenCalled();
    first.unmount();

    // When the budget gate is off, the team zero-cap notice uses the tracking-only copy.
    h.budgetData = { ...h.budgetData, budget_gate_enabled: false };
    renderTeamCard(adminCtx);
    fireEvent.change(screen.getByTestId('dalton-budget-new-member-cap-input'), {
      target: { value: '0' },
    });
    expect(
      screen.getByTestId('dalton-budget-new-member-cap-zero-warning'),
    ).toHaveTextContent('settings:dalton.budget.newMemberDailyCapZeroWarningGateOff');
  });

  it('clears new member default to null and maps encryption errors to localized copy', async () => {
    h.mutateAsync.mockRejectedValueOnce({
      response: {
        status: 503,
        data: { detail: { code: 'encryption_key_unconfigured', message: 'raw detail' } },
      },
    });
    renderTeamCard(adminCtx);

    fireEvent.change(screen.getByTestId('dalton-budget-new-member-cap-input'), {
      target: { value: '' },
    });
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));

    expect(
      await screen.findByText('settings:dalton.budget.errors.encryptionMissing'),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenLastCalledWith({
        new_member_daily_cap_usd: null,
      });
    });
  });

  it('enforces ctx-based single-entry visibility across multi-user and single-user OSS modes', () => {
    // Multi-user admin: mounts only in teamMembers, never in budget.
    h.isDaltonAuth = true;
    expect(teamBudgetSection(adminCtx)).toBe('teamMembers');
    expect(canShowDaltonTeamBudgetInMembers(adminCtx)).toBe(true);
    expect(canShowDaltonTeamBudgetInPersonal(adminCtx)).toBe(false);
    expect(canShowDaltonTeamBudgetCard(adminCtx)).toBe(true);

    const multiAdminAnchors = searchableSettings(false, adminCtx).map((e) => e.anchor);
    expect(multiAdminAnchors).toContain('dalton-team-budget');
    expect(multiAdminAnchors).not.toContain('dalton-team-budget-oss');

    // Multi-user non-admin: hidden even if isAdmin mock were true (no isAdmin shortcut when ctx is passed).
    h.isAdmin = true;
    expect(teamBudgetSection(internalCtx)).toBeNull();
    const internalRender = renderTeamCard(internalCtx);
    expect(screen.queryByTestId('dalton-team-budget-card')).not.toBeInTheDocument();
    internalRender.unmount();

    // Single-user OSS owner: mounts only in budget (below personal card), never in teamMembers.
    h.isDaltonAuth = false;
    expect(teamBudgetSection(ossOwnerCtx)).toBe('budget');
    expect(canShowDaltonTeamBudgetInMembers(ossOwnerCtx)).toBe(false);
    expect(canShowDaltonTeamBudgetInPersonal(ossOwnerCtx)).toBe(true);

    const ossAnchors = searchableSettings(false, ossOwnerCtx).map((e) => e.anchor);
    expect(ossAnchors).toContain('dalton-team-budget-oss');
    expect(ossAnchors).not.toContain('dalton-team-budget');

    const ossRender = renderTeamCard(ossOwnerCtx, 'dalton-team-budget-oss');
    expect(screen.getByTestId('dalton-team-budget-card')).toHaveAttribute(
      'id',
      'dalton-team-budget-oss',
    );
    ossRender.unmount();

    // Single-user OSS unresolved/non-owner: fail-closed.
    expect(teamBudgetSection(ossUnresolvedCtx)).toBeNull();
    renderTeamCard(ossUnresolvedCtx);
    expect(screen.queryByTestId('dalton-team-budget-card')).not.toBeInTheDocument();
  });

  it('saves and clears internal and external default subscription notional caps', async () => {
    renderTeamCard(adminCtx);

    const internalInput = screen.getByTestId(
      'dalton-budget-internal-notional-cap-input',
    ) as HTMLInputElement;
    const externalInput = screen.getByTestId(
      'dalton-budget-external-notional-cap-input',
    ) as HTMLInputElement;

    expect(internalInput).toHaveValue(null);
    expect(internalInput.value).toBe('');
    expect(externalInput).toHaveValue(200);

    // Save internal default and update external default in one Save click.
    fireEvent.change(internalInput, { target: { value: '150' } });
    fireEvent.change(externalInput, { target: { value: '250' } });
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        internal_notional_daily_cap_usd: 150,
        external_notional_daily_cap_usd: 250,
      });
    });

    // Clear both back to empty (unlimited -> null).
    fireEvent.change(internalInput, { target: { value: '' } });
    fireEvent.change(externalInput, { target: { value: '' } });
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenLastCalledWith({
        internal_notional_daily_cap_usd: null,
        external_notional_daily_cap_usd: null,
      });
    });
    expect(internalInput.value).toBe('');
    expect(externalInput.value).toBe('');

    // Zero warning and badInput rejection on external notional default.
    fireEvent.change(externalInput, { target: { value: '0' } });
    expect(
      screen.getByTestId('dalton-budget-external-notional-cap-zero-warning'),
    ).toHaveTextContent(/^settings:dalton\.budget\.teamNotionalDailyCapZeroWarning$/);

    setBadNumberInput(externalInput, true);
    fireEvent.change(externalInput, { target: { value: '' } });
    const prevCalls = h.mutateAsync.mock.calls.length;
    fireEvent.click(screen.getByTestId('dalton-team-budget-save'));
    expect(
      await screen.findByText('settings:dalton.budget.errors.invalidCap'),
    ).toBeInTheDocument();
    expect(h.mutateAsync).toHaveBeenCalledTimes(prevCalls);
  });
});
