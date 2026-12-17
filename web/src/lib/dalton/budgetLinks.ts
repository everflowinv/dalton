import { isDaltonAuth } from '@/config/daltonAuth';
import type { PageLinkSpec, RateLimitErrorInfo } from '@/utils/rateLimitError';

/**
 * Build the budget settings link shown on Dalton daily-limit admission banners and
 * mid-turn credit pause cards: multi-user deployments show "View usage", single-user
 * OSS deployments keep "Adjust daily budget".
 */
export function buildDaltonBudgetLinks(): PageLinkSpec[] {
  if (isDaltonAuth) {
    return [
      {
        label: 'View usage',
        labelKey: 'chat.errorLinkViewUsage',
        url: '/settings?tab=budget#dalton-budget',
      },
    ];
  }
  return [
    {
      label: '调整日预算',
      labelKey: 'dalton.budget.adjust',
      url: '/settings?tab=budget#dalton-budget',
    },
  ];
}

/**
 * Return the structured error payload for a Dalton daily-budget 429 admission
 * refusal, or null so non-Dalton 429s continue through the upstream handler.
 */
export function buildDaltonRateLimitError(
  info: RateLimitErrorInfo,
): { message: string; links: PageLinkSpec[] } | null {
  if (info.type !== 'dalton_daily_budget') {
    return null;
  }
  const message =
    typeof info.message === 'string' && info.message
      ? info.message
      : 'Rate limit exceeded. Please try again later.';
  return { message, links: buildDaltonBudgetLinks() };
}
