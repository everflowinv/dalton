import { apiErrorObject } from '@/api/errors';
import { isDaltonAuth } from '@/config/daltonAuth';
import type { DaltonSettingVisibilityContext } from '@/pages/Settings/panels/dalton/DaltonCosSharingCard';

const BUDGET_ERROR_CODE_KEYS: Record<string, string> = {
  invalid_budget_value: 'settings:dalton.budget.errors.invalidCap',
  budget_cap_too_small: 'settings:dalton.budget.errors.capTooSmall',
  budget_cap_too_large: 'settings:dalton.budget.errors.capTooLarge',
  invalid_task_cap: 'settings:dalton.budget.errors.invalidTaskCap',
  encryption_key_unconfigured: 'settings:dalton.budget.errors.encryptionMissing',
  admin_required: 'settings:dalton.budget.errors.adminRequired',
  session_auth_required: 'settings:dalton.budget.errors.adminSessionRequired',
  login_mode_required: 'settings:dalton.budget.errors.adminSessionRequired',
  admin_session_required: 'settings:dalton.budget.errors.adminSessionRequired',
};

/** Map structured budget API error codes to localized i18n keys without surfacing raw exception text. */
export function resolveBudgetSaveErrorKey(
  err: unknown,
  fallbackKey = 'settings:dalton.budget.errors.saveFailed',
): string {
  const detail = apiErrorObject(err);
  const code = typeof detail?.code === 'string' ? detail.code : null;
  if (code && BUDGET_ERROR_CODE_KEYS[code]) {
    return BUDGET_ERROR_CODE_KEYS[code];
  }
  return fallbackKey;
}

export type OptionalNonNegativeCapParseResult =
  | { ok: true; value: number | null }
  | { ok: false };

/**
 * Parse an optional non-negative USD daily cap input (blank -> null).
 * Rejects browser `badInput`, non-finite values, and negatives.
 */
export function parseOptionalNonNegativeCapInput(
  raw: string,
  badInput?: boolean,
): OptionalNonNegativeCapParseResult {
  if (badInput) return { ok: false };
  const trimmed = raw.trim();
  if (trimmed === '') return { ok: true, value: null };
  const num = Number(trimmed);
  if (!Number.isFinite(num) || num < 0) return { ok: false };
  return { ok: true, value: num };
}

/**
 * Parse an optional non-negative whole-number quota input (blank -> null).
 * Rejects browser `badInput`, decimals, non-finite values, and negatives.
 */
export function parseOptionalNonNegativeIntegerInput(
  raw: string,
  badInput?: boolean,
): OptionalNonNegativeCapParseResult {
  const parsed = parseOptionalNonNegativeCapInput(raw, badInput);
  if (!parsed.ok || parsed.value === null) return parsed;
  if (!Number.isInteger(parsed.value)) return { ok: false };
  return parsed;
}

/**
 * Build a partial cap update payload containing only keys whose parsed value
 * differs from the baseline (`null` only when cleared from a non-null value).
 */
export function diffOptionalCapUpdates<K extends string>(
  parsed: Partial<Record<K, number | null>>,
  baseline?: Partial<Record<K, number | null>> | null,
): Partial<Record<K, number | null>> {
  const patch: Partial<Record<K, number | null>> = {};
  for (const key of Object.keys(parsed) as K[]) {
    const next = parsed[key];
    if (next === undefined) continue;
    if (next !== (baseline?.[key] ?? null)) {
      patch[key] = next;
    }
  }
  return patch;
}

/**
 * Build a partial daily-cap update payload containing only fields whose parsed
 * value differs from the baseline (`null` only when cleared from a non-null value).
 */
export function diffDailyCapUpdates(
  parsed: {
    daily_cap_usd: number | null;
    notional_daily_cap_usd: number | null;
  },
  baseline?: {
    daily_cap_usd?: number | null;
    notional_daily_cap_usd?: number | null;
  } | null,
): { daily_cap_usd?: number | null; notional_daily_cap_usd?: number | null } {
  return diffOptionalCapUpdates(parsed, baseline);
}

/** Return true when a numeric input string explicitly parses to zero (not blank). */
export function isExplicitZeroInput(raw: string): boolean {
  const trimmed = raw.trim();
  if (trimmed === '') return false;
  const num = Number(trimmed);
  return Number.isFinite(num) && num === 0;
}

/** The backend admission floor when it is a usable positive amount, else null. */
export function positiveAdmissionFloor(floorUsd: number | null | undefined): number | null {
  return typeof floorUsd === 'number' && Number.isFinite(floorUsd) && floorUsd > 0
    ? floorUsd
    : null;
}

/**
 * Return true when a daily-cap input parses to a value strictly below the backend
 * admission floor (or explicitly 0 when no positive floor is known).
 */
export function isBelowAdmissionFloorInput(
  raw: string,
  floorUsd: number | null | undefined,
): boolean {
  const parsed = parseOptionalNonNegativeCapInput(raw);
  if (!parsed.ok || parsed.value === null) return false;
  const floor = positiveAdmissionFloor(floorUsd);
  return floor !== null ? parsed.value < floor : parsed.value === 0;
}

/** True only when the server explicitly reports the hard budget gate as off. */
export function isBudgetGateOff(
  source: { budget_gate_enabled?: boolean } | null | undefined,
): boolean {
  return source != null && source.budget_gate_enabled === false;
}

/** Pick active vs tracking-only warning copy using the shared budget gate state. */
export function selectGateAwareWarningKey(
  gateOff: boolean,
  activeKey: string,
  gateOffKey: string,
): string {
  return gateOff ? gateOffKey : activeKey;
}

export function canShowDaltonMembersCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  return isDaltonAuth && ctx?.callerTier === 'admin';
}

/**
 * Search index entry for the team members card (including per-member daily limits),
 * kept outside the card component so Settings search never statically imports it.
 */
export const DALTON_MEMBERS_SEARCH_ENTRIES = {
  daltonMembers: {
    section: 'teamMembers' as const,
    anchor: 'dalton-members',
    labelKey: 'settings:dalton.membersLabel',
    descKey: 'settings:dalton.membersDesc',
    keywords:
      '成员管理 成员列表 权限档位 管理员 内部成员 外部成员 改档 每日限额 每日总上限 订阅额度上限 花费上限 members tier role admin internal external daily limit spending cap subscription quota',
    visibleWhen: canShowDaltonMembersCard,
  },
} as const;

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
  '团队预算 新成员默认日预算 内部成员 外部成员 订阅每日上限 订阅额度默认 公司自动任务 每日现金上限 连接器每日搜索上限 连接器额度 搜索上限 每日次数上限 team budget new member default daily cap internal external subscription notional cap company cash cap connector daily quota search limit daily search cap';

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
