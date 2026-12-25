// @vitest-environment node
import { afterEach, describe, expect, it, vi } from 'vitest';
import { applyDaltonPublicConfig, resetDaltonPublicConfig } from '@/config/publicConfig';
import { buildDaltonBudgetLinks, buildDaltonRateLimitError } from '@/lib/dalton/budgetLinks';
import { buildRateLimitError } from '@/utils/rateLimitError';

const PORTAL = vi.hoisted(() => 'https://account.example.com');
vi.mock('@/config/supportLinks', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/supportLinks')>()),
  PLATFORM_URL: PORTAL,
}));
const t = (key: string) => key;

describe('Dalton budgetLinks and daily-budget 429 routing', () => {
  afterEach(() => {
    resetDaltonPublicConfig();
  });

  it('returns null from buildDaltonRateLimitError for non-Dalton 429 types', () => {
    expect(buildDaltonRateLimitError({ type: 'credit_limit', message: 'Denied.' })).toBeNull();
    expect(buildDaltonRateLimitError({ type: 'burst_limit' })).toBeNull();
    expect(buildDaltonRateLimitError({})).toBeNull();
  });

  it('routes dalton_daily_budget to Dalton budget settings with auth-mode-appropriate CTA', () => {
    applyDaltonPublicConfig({ auth_mode: 'oss' });
    expect(buildDaltonBudgetLinks()).toEqual([
      {
        label: '调整日预算',
        labelKey: 'dalton.budget.adjust',
        url: '/settings?tab=budget#dalton-budget',
      },
    ]);
    const ossResult = buildRateLimitError(
      {
        type: 'dalton_daily_budget',
        message: '今日剩余额度不足以开启新一轮对话，额度于每日 00:00（部署时区）重算。如需调整请联系管理员。',
      },
      t,
    );
    expect(ossResult).toEqual({
      message: '今日剩余额度不足以开启新一轮对话，额度于每日 00:00（部署时区）重算。如需调整请联系管理员。',
      links: [
        {
          label: '调整日预算',
          labelKey: 'dalton.budget.adjust',
          url: '/settings?tab=budget#dalton-budget',
        },
      ],
    });

    applyDaltonPublicConfig({ auth_mode: 'local' });
    const multiUserResult = buildRateLimitError(
      {
        type: 'dalton_daily_budget',
        message: 'Insufficient remaining daily quota to start a new turn.',
      },
      t,
    );
    expect(multiUserResult).toEqual({
      message: 'Insufficient remaining daily quota to start a new turn.',
      links: [
        {
          label: 'View usage',
          labelKey: 'chat.errorLinkViewUsage',
          url: '/settings?tab=budget#dalton-budget',
        },
      ],
    });
  });

  it('keeps non-Dalton 429 handling intact via buildRateLimitError', () => {
    applyDaltonPublicConfig({ auth_mode: 'local' });
    const result = buildRateLimitError(
      { type: 'credit_limit', message: 'Quota exhausted.' },
      t,
    );
    expect(result.message).toBe('Quota exhausted.');
    expect(result.links).toEqual([
      {
        url: `${PORTAL}/plans`,
        label: 'Manage plan',
        labelKey: 'chat.errorLinkManagePlan',
        external: true,
      },
      {
        url: `${PORTAL}/usage`,
        label: 'View usage',
        labelKey: 'chat.errorLinkViewUsage',
        external: true,
      },
    ]);
  });
});
