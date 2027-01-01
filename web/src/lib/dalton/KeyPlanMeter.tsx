import type { ReactNode } from 'react';
import { useQueries, useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api } from '@/api/client';
import type { PlanReading } from '@/api/model';
import { isSubscriptionProvider, subscriptionKey, type SubscriptionProvider } from '@/api/oauth';
import { MeterHeader, PickerSubscriptionMeter, type PlanUse } from '@/components/modelAccess/PlanUsage';
import { usePayerLabel } from '@/hooks/usePayerLabel';
import { CLAUDE_CODE } from '@/lib/claudeCode';
import { planWindows, rowLimit, type PlanClock } from '@/lib/claudeCodePlan';
import type { CredentialScope } from '@/lib/dalton/credentialRoutes';
import { isSubscription, subscriptionPayer, type Payer } from '@/lib/modelPayer';
import { SERVER_KEY } from '@/lib/ownKey';

/**
 * The coding plan whose use heads a list of models. The payer names it when it
 * is the member's own key, whichever catalog the models came from. A server or
 * team key has no such payer, so there every model has to belong to one plan.
 */
export function codingPlanProviderOf(
  models: readonly string[],
  metadata: Record<string, { provider?: string; access_type?: string }> | undefined,
  payer?: Payer,
): string | null {
  if (isSubscription(payer)) {
    const provider = payer.slice(subscriptionPayer().length);
    return provider === CLAUDE_CODE || isSubscriptionProvider(provider) ? null : provider;
  }
  if (models.length === 0) return null;
  let found: string | null = null;
  for (const m of models) {
    const meta = metadata?.[m];
    if (meta?.access_type !== 'coding_plan' || !meta.provider) return null;
    if (found === null) found = meta.provider;
    else if (found !== meta.provider) return null;
  }
  return found;
}

export async function getKeyPlanUsage(
  provider: string,
  scope?: CredentialScope,
): Promise<PlanReading | null> {
  const { data } = await api.get(`/api/v1/dalton/plan-usage/${encodeURIComponent(provider)}`, {
    params: scope ? { scope } : undefined,
  });
  return (data as PlanReading | null) ?? null;
}

export function useKeyPlanUsage(provider: string | null, scope?: CredentialScope) {
  return useQuery({
    queryKey: ['dalton', 'planUsage', provider, scope ?? null] as const,
    queryFn: () => getKeyPlanUsage(provider!, scope),
    enabled: !!provider,
    staleTime: 30_000,
    retry: false,
  });
}

function queryScopeForRow(
  row: { masked_key?: string | null; source?: CredentialScope | null },
  scope?: CredentialScope,
): CredentialScope | undefined {
  if (scope === 'personal' && (row.masked_key === SERVER_KEY || row.source === 'team')) {
    return undefined;
  }
  return scope;
}

/** Plan usage reads for all key-based coding-plan rows (`access_type === 'coding_plan'`). */
export function useCodingPlanUses(
  providers: readonly {
    provider: string;
    display_name: string;
    access_type?: string;
    masked_key?: string | null;
    source?: CredentialScope | null;
  }[],
  clock: PlanClock,
  scope?: CredentialScope,
): Partial<Record<string, PlanUse | null>> {
  const targets = providers.filter((p) => p.access_type === 'coding_plan');
  const results = useQueries({
    queries: targets.map((p) => {
      const rowScope = queryScopeForRow(p, scope);
      return {
        queryKey: ['dalton', 'planUsage', p.provider, rowScope ?? null] as const,
        queryFn: () => getKeyPlanUsage(p.provider, rowScope),
        staleTime: 30_000,
        retry: false,
      };
    }),
  });
  const out: Partial<Record<string, PlanUse | null>> = {};
  targets.forEach((p, idx) => {
    const plan = results[idx]?.data;
    out[p.provider] = plan && planWindows(plan, clock.now).length > 0
      ? {
          maker: 'chatgpt',
          plan,
          limit: rowLimit(plan, clock.now),
          asOf: { key: 'dalton:planUsage.asOfProvider', name: p.display_name },
        }
      : null;
  });
  return out;
}

/** Dalton wrapper around `PickerSubscriptionMeter` keeping `dalton:` copy out of upstream `PlanUsage.tsx`. */
export function DaltonPickerSubscriptionMeter({
  provider,
  beside,
  fallback,
}: {
  provider: SubscriptionProvider;
  beside?: ReactNode;
  fallback: ReactNode;
}) {
  const { t } = useTranslation();
  const unread = provider === 'codex-oauth'
    ? undefined
    : t('dalton:planUsage.meter.unread', { name: t(`models:modelAccess.${subscriptionKey(provider)}.name`) });
  return <PickerSubscriptionMeter provider={provider} beside={beside} fallback={fallback} unread={unread} />;
}

/** Model picker header for a key-based coding plan; falls back untouched when null or loading. */
export function PickerKeyPlanMeter({
  provider,
  beside,
  fallback,
}: {
  provider: string;
  beside?: ReactNode;
  fallback: ReactNode;
}) {
  const { t } = useTranslation();
  const payerLabel = usePayerLabel();
  const title = payerLabel(subscriptionPayer(provider));
  const { data, isError } = useKeyPlanUsage(provider);
  if (!data && !isError) return <>{fallback}</>;
  return (
    <MeterHeader
      title={title}
      beside={beside}
      plan={data}
      empty={t('dalton:planUsage.meter.unread', { name: title })}
    />
  );
}
