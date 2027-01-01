import { SUBSCRIPTIONS, type Subscription, type SubscriptionProvider } from '@/api/oauth';
import type { PlanUse } from '@/components/modelAccess/PlanUsage';
import { useSubscriptionUsage } from '@/hooks/useSubscriptionUsage';
import { planWindows, rowLimit, type PlanClock } from '@/lib/claudeCodePlan';
import type { CredentialScope } from '@/lib/dalton/credentialRoutes';

const METERED_SUBSCRIPTIONS = SUBSCRIPTIONS.filter((s) => s.usage);

const AS_OF_BY_PROVIDER: Partial<Record<SubscriptionProvider, PlanUse['asOf']>> = {
  'claude-oauth': { key: 'dalton:planUsage.asOfClaude' },
  'antigravity-oauth': { key: 'dalton:planUsage.asOfAntigravity' },
  'xai-oauth': { key: 'dalton:planUsage.asOfGrok' },
};

function asOfFor(sub: Subscription): PlanUse['asOf'] {
  if (sub.provider === 'codex-oauth') return undefined;
  return AS_OF_BY_PROVIDER[sub.provider] ?? { key: 'dalton:planUsage.asOfProvider', name: sub.name };
}

/** Plan usage reads derived from `SUBSCRIPTIONS` entries with `usage: true`. */
export function useSubscriptionPlanUses(
  clock: PlanClock,
  options: { enabled?: boolean; scope?: CredentialScope },
): Partial<Record<string, PlanUse | null>> {
  const out: Partial<Record<string, PlanUse | null>> = {};
  for (const sub of METERED_SUBSCRIPTIONS) {
    // eslint-disable-next-line react-hooks/rules-of-hooks -- SUBSCRIPTIONS is a module-level constant, so call order is fixed.
    const plan = useSubscriptionUsage(sub.provider, options).data;
    out[sub.provider] = plan && planWindows(plan, clock.now).length > 0
      ? { maker: 'chatgpt', plan, limit: rowLimit(plan, clock.now), asOf: asOfFor(sub) }
      : null;
  }
  return out;
}
