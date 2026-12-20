import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';

/**
 * Workspace sharing settings entry gate: shown only to confirmed internal
 * members when either sharing or team memory capability is enabled.
 */
export function useWorkspaceSharingEntry(): boolean {
  const identity = useCallerIdentity();
  const { hasCapability } = useCapabilities();
  return (
    identity.isInternal &&
    (hasCapability('colleague_sharing') || hasCapability('conversation_archive'))
  );
}
