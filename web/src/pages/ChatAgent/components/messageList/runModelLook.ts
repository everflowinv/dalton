import { useTranslation } from 'react-i18next';
import { useCachedSelectorModelContext } from '@/hooks/useModelName'; // DALTON-HOOK(subagent-actual-model)
import { resolveSelectorModelDisplay } from '@/lib/antigravitySeries'; // DALTON-HOOK(subagent-actual-model)
import { effortLabelFor } from '@/lib/effortLabels';
import { llmProviderArt, nameBesideMark } from '@/lib/providerArt';
import type { RunModel, TurnModel } from '@/types/chat';

export type ModelLookInput = RunModel | (TurnModel & { provider?: string; displayName?: string });
export type ModelLookCatalog = ReturnType<typeof useCachedSelectorModelContext>;

/** How a run's model reads wherever it is named: its display name, the mark
 *  the model menu draws for it (the catalog's own provider, so a Claude Code
 *  row's is Claude Code's, not the API's, else the run's), the name without
 *  the brand word that mark stands for, its effort, and all of it as a screen
 *  reader hears it. */
export function useRunModelLook(model: ModelLookInput) {
  return useModelLook(model, useCachedSelectorModelContext());
}

export function useModelLook(model: ModelLookInput, catalog?: ModelLookCatalog): {
  name: string;
  provider: string;
  shown: string;
  effort: string | null;
  marked: boolean;
  spoken: string;
  hasCatalogName: boolean;
} {
  const { t } = useTranslation();
  // DALTON-HOOK(subagent-actual-model): reuse the composer model selector's naming helper
  // (Antigravity series + effort, catalog metadata, and server fallbackDisplayName).
  const { name, seriesEffort, hasCatalogName } = resolveSelectorModelDisplay(model.id, {
    seriesCatalog: catalog?.seriesCatalog,
    rawMetadata: catalog?.rawMetadata,
    metadata: catalog?.metadata,
    customModels: catalog?.customModels,
    fallbackDisplayName: model.displayName,
  });
  const provider = catalog?.metadata?.[model.id]?.provider ?? model.provider ?? '';
  const effort = effortLabelFor(t, model.effort ?? seriesEffort ?? null);
  return {
    name,
    provider,
    shown: nameBesideMark(name, provider).shown,
    effort,
    marked: !!(provider && llmProviderArt(provider)),
    spoken: effort ? t('chat.runModel.withEffort', { model: name, effort }) : name,
    hasCatalogName,
  };
}
