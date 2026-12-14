import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { useAllModels } from '@/hooks/useAllModels';
// DALTON-HOOK(antigravity-series): format Antigravity variants as Series · Effort to match the composer pill.
import { formatComposerModelLabel } from '@/lib/dalton/composerModelLabel';

/** Prints a model the way the composer pill does, so a notice names it as
 *  the control it sits on. */
export function useComposerModelLabel(): (model: string) => string {
  const { t } = useTranslation(); // DALTON-HOOK(antigravity-series)
  const { metadata, seriesCatalog, rawApiResponse, customModels } = useAllModels();
  const rawMetadata = rawApiResponse?.model_metadata ?? null; // DALTON-HOOK(antigravity-series)
  return useCallback(
    // DALTON-HOOK(antigravity-series)
    (model: string) => formatComposerModelLabel(model, { metadata, seriesCatalog, rawMetadata, customModels, t }),
    [metadata, seriesCatalog, rawMetadata, customModels, t],
  );
}
