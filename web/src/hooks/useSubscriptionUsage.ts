import { useQuery } from '@tanstack/react-query';
import { getSubscriptionUsage, subscriptionKey, type SubscriptionProvider } from '@/api/oauth';
import { useCredentialScope, type CredentialScope } from '@/lib/dalton/credentialRoutes'; // DALTON-HOOK(personal-credentials)
import { queryKeys } from '@/lib/queryKeys';
import { useOAuthStatus } from './useConfiguredProviders';

/** How much of a sign-in's plan is used, read again as a surface that shows
 *  it opens. A read that fails keeps the last one, whose age the meter tells. */
export function useSubscriptionUsage(
  provider: SubscriptionProvider,
  options: { enabled?: boolean; scope?: CredentialScope } = {}, // DALTON-HOOK(standalone-core) // DALTON-HOOK(personal-credentials)
) {
  const enabled = options.enabled ?? true;
  const contextScope = useCredentialScope(); // DALTON-HOOK(personal-credentials)
  const scope = options.scope ?? contextScope; // DALTON-HOOK(personal-credentials)
  const { data: status, isPending } = useOAuthStatus(provider, { enabled, scope }); // DALTON-HOOK(standalone-core) // DALTON-HOOK(personal-credentials)
  const accountId = status?.account_id ?? null;
  return useQuery({
    queryKey: queryKeys.oauth.usage(subscriptionKey(provider), accountId, scope), // DALTON-HOOK(personal-credentials)
    queryFn: async () => {
      const usage = await getSubscriptionUsage(provider, scope); // DALTON-HOOK(personal-credentials)
      // The server answers for the account connected now, which a status read
      // before a reconnect does not name yet.
      // DALTON-HOOK(personal-credentials): a team account's usage comes without its number.
      if (usage && usage.account_id !== null && accountId !== null && usage.account_id !== accountId) throw new Error('usage of another account');
      return usage;
    },
    enabled: enabled && !isPending && status?.state !== 'disconnected', // DALTON-HOOK(standalone-core)
    // As long as the server serves one answer (`subscription_usage.FRESH_S`).
    staleTime: 30_000,
    retry: false,
  });
}
