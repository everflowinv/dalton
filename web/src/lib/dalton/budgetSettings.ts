import { apiErrorObject } from '@/api/errors';
import { isDaltonAuth } from '@/config/daltonAuth';
import type { DaltonSettingVisibilityContext } from '@/pages/Settings/panels/dalton/DaltonCosSharingCard';

const BUDGET_ERROR_CODE_KEYS: Record<string, string> = {
  invalid_budget_value: 'settings:dalton.budget.errors.invalidCap',
  invalid_task_cap: 'settings:dalton.budget.errors.invalidTaskCap',
  encryption_key_unconfigured: 'settings:dalton.budget.errors.encryptionMissing',
  admin_required: 'settings:dalton.budget.errors.adminRequired',
  session_auth_required: 'settings:dalton.budget.errors.adminSessionRequired',
  login_mode_required: 'settings:dalton.budget.errors.adminSessionRequired',
  admin_session_required: 'settings:dalton.budget.errors.adminSessionRequired',
};

/** Map structured budget API error codes to localized i18n keys without surfacing raw exception text. */
export function resolveBudgetSaveErrorKey(err: unknown): string {
  const detail = apiErrorObject(err);
  const code = typeof detail?.code === 'string' ? detail.code : null;
  if (code && BUDGET_ERROR_CODE_KEYS[code]) {
    return BUDGET_ERROR_CODE_KEYS[code];
  }
  return 'settings:dalton.budget.errors.saveFailed';
}

/** Return true when a numeric input string explicitly parses to zero (not blank). */
export function isExplicitZeroInput(raw: string): boolean {
  const trimmed = raw.trim();
  if (trimmed === '') return false;
  const num = Number(trimmed);
  return Number.isFinite(num) && num === 0;
}

/** True only when the server explicitly reports the hard budget gate as off. */
export function isBudgetGateOff(
  source: { budget_gate_enabled?: boolean } | null | undefined,
): boolean {
  return source != null && source.budget_gate_enabled === false;
}

/**
 * Single source of truth for where the team budget card mounts:
 * - `'teamMembers'` in multi-user Dalton auth mode for verified admins;
 * - `'budget'` in single-user OSS mode (no Team Members section, local owner web session writes team defaults);
 * - `null` otherwise (non-admins, external members, unresolved identity).
 */
export function teamBudgetSection(
  ctx?: DaltonSettingVisibilityContext | null,
): 'teamMembers' | 'budget' | null {
  if (!ctx) return null;
  if (isDaltonAuth) {
    return ctx.callerTier === 'admin' ? 'teamMembers' : null;
  }
  return ctx.isSingleUserOss === true ? 'budget' : null;
}

export function canShowDaltonTeamBudgetInMembers(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  return teamBudgetSection(ctx) === 'teamMembers';
}

export function canShowDaltonTeamBudgetInPersonal(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  return teamBudgetSection(ctx) === 'budget';
}

export function canShowDaltonTeamBudgetCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  return teamBudgetSection(ctx) !== null;
}

const TEAM_BUDGET_SEARCH_KEYWORDS =
  '团队预算 新成员默认日预算 公司自动任务 每日现金上限 team budget new member default daily cap company cash cap';

/**
 * Search index entries for the team budget card, kept outside the card component so
 * Settings search and CommandPalette never statically import budget card UI.
 */
export const DALTON_TEAM_BUDGET_SEARCH_ENTRIES = {
  daltonTeamBudget: {
    section: 'teamMembers' as const,
    anchor: 'dalton-team-budget',
    labelKey: 'settings:dalton.teamBudgetLabel',
    descKey: 'settings:dalton.teamBudgetDesc',
    keywords: TEAM_BUDGET_SEARCH_KEYWORDS,
    visibleWhen: canShowDaltonTeamBudgetInMembers,
  },
  daltonTeamBudgetOss: {
    section: 'budget' as const,
    anchor: 'dalton-team-budget-oss',
    labelKey: 'settings:dalton.teamBudgetLabel',
    descKey: 'settings:dalton.teamBudgetDesc',
    keywords: TEAM_BUDGET_SEARCH_KEYWORDS,
    visibleWhen: canShowDaltonTeamBudgetInPersonal,
  },
} as const;
