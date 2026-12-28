import { useCallback, useId } from 'react';
import { Navigate, useNavigate } from 'react-router';
import { useTranslation } from 'react-i18next';
import { WizardStepHeader } from '@/components/ui/wizard';
import { AntigravityConnect } from '@/components/dalton/AntigravityConnect'; // DALTON-HOOK(native-oauth-ui)
import { DeviceConnect } from '@/components/modelAccess/DeviceConnect';
import { isSubscriptionProvider, subscriptionKey } from '@/api/oauth';
import { ClaudeConnect } from '@/components/dalton/ClaudeConnect';
import { useProviderConnected, type LocationState } from './shared';
import { SetupFooter } from '../../SetupFooter';
// DALTON-HOOK(team-credentials): a non-PM member under team sharing cannot
// connect the shared credential (the server refuses every connect step).
import { isDaltonAuth } from '@/config/daltonAuth';
import { useTeamCredentials } from '@/hooks/useTeamCredentials';
import { SetupSubscriptionConnectGuard } from '@/components/dalton/TeamCredentialHint'; // DALTON-HOOK(personal-credentials)

/** A subscription sign-in inside the wizard: the shared flow, then on to the
 *  model step (or back to the page that sent the user here). */
export function SubscriptionConnect({ state }: { state: LocationState }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const connected = useProviderConnected(state.answering === true);
  const headingId = useId();
  const { isShared: isTeamShared, canManage } = useTeamCredentials();
  const teamManagedByAdmin = isDaltonAuth && isTeamShared && !canManage;
  const provider = state.provider && isSubscriptionProvider(state.provider) ? state.provider : 'codex-oauth';
  const key = subscriptionKey(provider);
  const displayName = state.displayName ?? provider;
  const done = useCallback(() => {
    connected({ method: 'oauth', list: 'oauth', provider, displayName, modelsFrom: state.modelsFrom ?? provider, justConnected: true });
  }, [connected, provider, displayName, state.modelsFrom]);

  // A reload keeps the page's state, which can name a sign-in since removed.
  if (state.provider && state.provider !== provider) {
    return <Navigate to="/setup/provider" replace state={{ list: 'oauth', answering: state.answering }} />;
  }

  return (
    <div>
      <WizardStepHeader
        titleId={headingId}
        title={t('setup:connectTitle', { provider: t(`models:modelAccess.${key}.name`) })}
        helper={t(`models:modelAccess.${key}.intro`)}
      />
      {/* DALTON-HOOK(personal-credentials): team-managed / team-sourced subscriptions (incl. needs_reauth) never start personal sign-in */}
      <SetupSubscriptionConnectGuard provider={provider} teamManagedByAdmin={teamManagedByAdmin}>
        {/* DALTON-HOOK(native-oauth-ui): Antigravity signs in with a browser flow, not a device code. */}
        {provider === 'claude-oauth'
          ? <ClaudeConnect onConnected={done} />
          : provider === 'antigravity-oauth'
            ? <AntigravityConnect key={provider} provider={provider} onConnected={done} />
            : <DeviceConnect key={provider} provider={provider} onConnected={done} />}
      </SetupSubscriptionConnectGuard>
      <SetupFooter
        back={{ label: t('setup:back'), onClick: () => navigate('/setup/provider', { state: { list: 'oauth', answering: state.answering } }) }}
        primary={null}
      />
    </div>
  );
}

