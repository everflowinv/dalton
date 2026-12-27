import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import type { SubscriptionProvider } from '@/api/oauth';
import { useConfiguredProviders, type ConfiguredProvider } from '@/hooks/useConfiguredProviders';
import { canDisconnectConfiguredProvider, isTeamSourcedProvider } from '@/lib/dalton/credentialRoutes';
import { cn } from '@/lib/utils';

/** Wrappable notice pointing users to Team Settings for team-managed model credentials. */
export function TeamCredentialManageHint({ className }: { className?: string }) {
  const { t } = useTranslation();
  return (
    <p
      className={cn('min-w-0 text-xs break-words', className)}
      style={{ color: 'var(--color-text-tertiary)' }}
    >
      {t('models:modelAccess.teamManageInSettingsHint')}
    </p>
  );
}

/**
 * Action/hint slot for a provider row inside the Setup wizard's ConnectedSummary.
 * Team-sourced entries render a wrappable full-width hint (no disconnect/remove);
 * personal entries render the standard Remove / Disconnect button when allowed.
 */
export function SetupConnectedProviderAction({
  provider,
  canRemove,
  onRemove,
}: {
  provider: ConfiguredProvider;
  canRemove: boolean;
  onRemove: (provider: ConfiguredProvider) => void;
}) {
  const { t } = useTranslation();
  if (isTeamSourcedProvider(provider)) {
    return <TeamCredentialManageHint className="basis-full" />;
  }
  if (!canRemove || !canDisconnectConfiguredProvider(provider)) {
    return null;
  }
  return (
    <button
      type="button"
      onClick={() => onRemove(provider)}
      className="inline-flex h-9 items-center text-xs shrink-0 px-2 rounded transition-colors hover:opacity-80 md:h-auto md:py-1"
      style={{ color: 'var(--color-loss)' }}
    >
      {provider.access_type === 'oauth' ? t('setup:disconnectProvider') : t('setup:removeProvider')}
    </button>
  );
}

/**
 * Guards subscription sign-in inside the Setup wizard.
 * - Non-admin member under team sharing: renders the team-managed notice.
 * - Any team-sourced subscription (including `needs_reauth`): never starts a
 *   personal OAuth flow; renders the Team Settings hint instead.
 * Reuses `isTeamSourcedProvider` (the same source predicate as disconnect).
 */
export function SetupSubscriptionConnectGuard({
  provider,
  teamManagedByAdmin,
  children,
}: {
  provider: SubscriptionProvider;
  teamManagedByAdmin: boolean;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const { providers, isLoading } = useConfiguredProviders();
  if (teamManagedByAdmin) {
    return (
      <p className="min-w-0 text-xs break-words" style={{ color: 'var(--color-text-tertiary)' }}>
        {t('models:modelAccess.teamManagedByAdmin')}
      </p>
    );
  }
  if (isLoading) {
    return null;
  }
  const existing = providers.find((p) => p.provider === provider);
  if (isTeamSourcedProvider(existing)) {
    return <TeamCredentialManageHint />;
  }
  return <>{children}</>;
}
