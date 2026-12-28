import { useTranslation } from 'react-i18next';
import { SIGN_IN_PLANS, subscriptionKey, type SubscriptionProvider } from '@/api/oauth';
// DALTON-HOOK(standalone-core): list subscription OAuth sign-ins only once native_oauth_sync is known on
import { useCapabilities } from '@/hooks/useCapabilities';
import { CLAUDE_CODE, CLAUDE_CODE_CONNECTION, type ClaudeCodeChoice } from '@/lib/claudeCode';
import { ProviderRow } from './KeyProviderPicker';
import { ProviderChoice } from './ProviderChoices';
import type { ProviderGroup } from './providerOptions';

/**
 * Every subscription the account can connect: the plans it signs in to, then
 * the coding plans it adds with a key. Settings and the setup wizard list them
 * the same way, Claude Code (`claudeCode`) among them, with where it stands,
 * whenever the server offers it. A list a rule keeps the user's own sign-ins
 * off (`signIns` false) lists none of the sign-ins.
 */
export function SubscriptionChoices({
  planGroups,
  configured,
  onPickSignIn,
  onPickPlan,
  claudeCode,
  signIns = true,
  claudeSignIn = true, // DALTON-HOOK(claude-oauth): false where the Claude sign-in is left to Settings
  // DALTON-HOOK(dalton-setup): allow callers (e.g. Dalton ModelStep) to restrict sign-ins to curated-candidate providers
  allowedSignIns,
}: {
  planGroups: readonly ProviderGroup[];
  configured: ReadonlySet<string>;
  onPickSignIn: (provider: SubscriptionProvider) => void;
  onPickPlan: (group: ProviderGroup) => void;
  claudeCode?: ClaudeCodeChoice;
  signIns?: boolean;
  claudeSignIn?: boolean;
  allowedSignIns?: ReadonlySet<string>;
}) {
  const { t } = useTranslation();
  // DALTON-HOOK(standalone-core): list subscription OAuth sign-ins only once native_oauth_sync is known on
  const { capabilityState } = useCapabilities();
  const signInsEnabled = signIns && capabilityState('native_oauth_sync') === 'on';
  const offered = (provider: SubscriptionProvider) =>
    (!allowedSignIns || allowedSignIns.has(provider))
    && (provider !== 'claude-oauth' || claudeSignIn);
  return (
    <div className="flex flex-col gap-3">
      {signInsEnabled && (
      <section className="flex flex-col gap-1">
        <h4 className="px-3 text-xs font-medium" style={{ color: 'var(--color-text-tertiary)' }}>
          {t('models:modelAccess.signInPlans')}
        </h4>
        <ul className="flex flex-col gap-1">
          {SIGN_IN_PLANS.filter((plan) => plan === CLAUDE_CODE || offered(plan)).map((plan) => (plan === CLAUDE_CODE ? claudeCode && (
            <ProviderChoice
              key={plan}
              markProvider={plan}
              name={CLAUDE_CODE_CONNECTION.display_name}
              note={t(claudeCode.note)}
              connected={claudeCode.status === 'connected'}
              status={claudeCode.status === 'connected' ? undefined : claudeCode.status}
              onPick={claudeCode.onPick}
            />
          ) : (
            <ProviderChoice
              key={plan}
              markProvider={plan}
              name={t(`models:modelAccess.${subscriptionKey(plan)}.name`)}
              note={t(`models:modelAccess.${subscriptionKey(plan)}.pickNote`)}
              connected={configured.has(plan)}
              onPick={() => onPickSignIn(plan)}
            />
          )))}
        </ul>
      </section>
      )}
      {planGroups.length > 0 && (
        <section className="flex flex-col gap-1">
          <h4 className="px-3 text-xs font-medium" style={{ color: 'var(--color-text-tertiary)' }}>
            {t('models:modelAccess.codingPlans')}
          </h4>
          <ul className="flex flex-col gap-1">
            {planGroups.map((g) => <ProviderRow key={g.group} g={g} configured={configured} onPick={onPickPlan} layout="list" />)}
          </ul>
        </section>
      )}
    </div>
  );
}
