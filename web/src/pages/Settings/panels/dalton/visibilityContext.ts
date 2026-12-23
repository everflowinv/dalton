import type { CapabilityId } from '@/hooks/useCapabilities';
import type { FeatureState } from '@/types/api';

export interface DaltonSettingVisibilityContext {
  callerTier?: string | null;
  callerTierPending?: boolean;
  callerTierError?: boolean;
  canInvite?: boolean;
  isPm?: boolean;
  discordChannelsAdmin?: boolean;
  weixinAllowExternal?: boolean;
  hasPersonalIntegrations?: boolean;
  capabilities?: ReadonlySet<CapabilityId>;
  capabilitiesLoading?: boolean;
  isSingleUserOss?: boolean;
  /** The person's feature flags, for the switches General draws. */
  features?: readonly FeatureState[];
  /** Whether artifact publishing / inline comments are enabled (`useCapabilities().artifactCommentsEnabled`). */
  artifactCommentsEnabled?: boolean;
}
