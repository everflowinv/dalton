import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { payerLabel, subscriptionPayer, type Payer } from '@/lib/modelPayer';
import { formatPersonalOrTeamPayerLabel, usePayerCredentialScopeResolver } from '@/lib/dalton/personalCredentials'; // DALTON-HOOK(personal-credentials)
import { useClaudeSignInLifecycle } from './useClaudeSignInEnd';
import { useProviderCatalog } from './useProviderCatalog';

const CLAUDE_SIGN_IN = subscriptionPayer('claude-oauth');

/** A payer's badge text, a coding plan named as the catalog names it, and the
 *  Claude sign-in marked legacy once the deployment set it an end day, unless
 *  the caller asks for the bare name (`markLegacy: false`). */
export function usePayerLabel(): (payer: Payer, options?: { markLegacy?: boolean }) => string {
  const { t } = useTranslation();
  const { entryFor } = useProviderCatalog();
  const legacy = useClaudeSignInLifecycle() !== 'active';
  const resolveScope = usePayerCredentialScopeResolver(); // DALTON-HOOK(personal-credentials)
  return useCallback(
    (payer: Payer, { markLegacy = true }: { markLegacy?: boolean } = {}) => {
      const label = payerLabel(t, payer, (provider) => entryFor(provider)?.display_name);
      const base = markLegacy && legacy && payer === CLAUDE_SIGN_IN ? t('models:modelAccess.claude.legacyName', { name: label }) : label;
      return formatPersonalOrTeamPayerLabel(t, payer, base, resolveScope(payer)); // DALTON-HOOK(personal-credentials)
    },
    [t, entryFor, legacy, resolveScope], // DALTON-HOOK(personal-credentials)
  );
}
