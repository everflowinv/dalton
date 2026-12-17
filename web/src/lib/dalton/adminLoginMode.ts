import { isDaltonAuth } from '@/config/daltonAuth';
import type { CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';

/**
 * True when the deployment runs without administrator login (single-user OSS),
 * so admin-session-only writes (team channels, ops notify targets) are unavailable.
 * Shared by render and submit paths so both judge the same way.
 */
export function isAdminLoginUnavailable(
  identity: Pick<CallerIdentitySnapshot, 'isSingleUserOss' | 'authMode' | 'status' | 'isMultiUserAuth'>,
): boolean {
  return (
    identity.isSingleUserOss ||
    identity.authMode === 'oss' ||
    (!isDaltonAuth && identity.status === 'ready' && !identity.isMultiUserAuth)
  );
}
