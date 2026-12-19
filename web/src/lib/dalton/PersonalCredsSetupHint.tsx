import { useTranslation } from 'react-i18next';
import { isDaltonBuild } from '@/config/brand';
import { useCapabilities } from '@/hooks/useCapabilities';
import { SetupNote } from '@/pages/Setup/answers/parts';

/**
 * Quiet one-line onboarding hint shown on `DefaultStep` in Dalton builds when
 * team models are available, pointing members to Settings → Model if they later
 * want to connect personal API keys (and subscriptions when `native_oauth_sync`
 * is on). Adds no required steps or inputs.
 */
export function PersonalCredsSetupHint({ teamAvailable }: { teamAvailable: boolean }) {
  const { t } = useTranslation();
  const enabled = isDaltonBuild && teamAvailable;
  const { capabilityState } = useCapabilities({ enabled });
  if (!enabled) return null;
  const key = capabilityState('native_oauth_sync') === 'on'
    ? 'settings:modelAccess.onboardingPersonalHintWithSub'
    : 'settings:modelAccess.onboardingPersonalHintKeysOnly';
  return (
    <SetupNote>
      <span data-testid="personal-creds-setup-hint">{t(key)}</span>
    </SetupNote>
  );
}
