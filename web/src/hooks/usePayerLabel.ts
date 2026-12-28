import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { payerLabel, type Payer } from '@/lib/modelPayer';
import { formatPersonalOrTeamPayerLabel, usePayerCredentialScopeResolver } from '@/lib/dalton/personalCredentials'; // DALTON-HOOK(personal-credentials)
import { useProviderCatalog } from './useProviderCatalog';

/** A payer's badge text, a coding plan named as the catalog names it. */
export function usePayerLabel(): (payer: Payer) => string {
  const { t } = useTranslation();
  const { entryFor } = useProviderCatalog();
  const resolveScope = usePayerCredentialScopeResolver(); // DALTON-HOOK(personal-credentials)
  return useCallback(
    (payer: Payer) => {
      const label = payerLabel(t, payer, (provider) => entryFor(provider)?.display_name);
      return formatPersonalOrTeamPayerLabel(t, payer, label, resolveScope(payer)); // DALTON-HOOK(personal-credentials)
    },
    [t, entryFor, resolveScope], // DALTON-HOOK(personal-credentials)
  );
}
