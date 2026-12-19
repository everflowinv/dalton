import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { queryKeys } from '../lib/queryKeys';
import { getUserApiKeys, updateUserApiKeys } from '../api/model';
import { apiKeysQueryKey, useCredentialScope, type CredentialScope } from '@/lib/dalton/credentialRoutes'; // DALTON-HOOK(personal-credentials)

/**
 * Shared hook for the current user's BYOK API keys.
 * All consumers share a single cached entry keyed by queryKeys.user.apiKeys().
 */
export function useApiKeys({ enabled = true, scope }: { enabled?: boolean; scope?: CredentialScope } = {}) { // DALTON-HOOK(personal-credentials)
  const contextScope = useCredentialScope(); // DALTON-HOOK(personal-credentials)
  const activeScope = scope ?? contextScope; // DALTON-HOOK(personal-credentials)
  const { data, ...rest } = useQuery({
    queryKey: apiKeysQueryKey(activeScope), // DALTON-HOOK(personal-credentials)
    queryFn: () => (activeScope === 'team' ? getUserApiKeys('team') : getUserApiKeys()), // DALTON-HOOK(personal-credentials)
    enabled,
    staleTime: 5 * 60_000,
    retry: false,
  });
  return { apiKeys: data ?? null, ...rest };
}

/**
 * Mutation hook for updating (setting / enabling) BYOK API keys.
 * Invalidates the apiKeys cache and platform models cache on success,
 * since BYOK key changes affect which models are accessible via the platform.
 */
export function useUpdateApiKeys(scope?: CredentialScope) { // DALTON-HOOK(personal-credentials)
  const queryClient = useQueryClient();
  const contextScope = useCredentialScope(); // DALTON-HOOK(personal-credentials)
  const activeScope = scope ?? contextScope; // DALTON-HOOK(personal-credentials)
  return useMutation({
    mutationFn: (payload: Record<string, unknown>) => (activeScope ? updateUserApiKeys(payload, activeScope) : updateUserApiKeys(payload)), // DALTON-HOOK(personal-credentials)
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.user.apiKeys() });
      queryClient.invalidateQueries({ queryKey: queryKeys.platform.models() });
    },
  });
}
