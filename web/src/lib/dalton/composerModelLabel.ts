import type { ModelMetadataEntry } from '@/hooks/useFilteredModels';
import { getModelDisplayName } from '@/components/ui/chat-input.helpers';
import { formatAntigravityVariantLabel, type InspectAntigravityOptions } from '@/lib/antigravitySeries';

/** A model as the composer pill prints it: Antigravity variants as
 *  Series · Effort, everything else by its display name. */
export function formatComposerModelLabel(
  model: string,
  options: InspectAntigravityOptions & {
    metadata?: Record<string, ModelMetadataEntry>;
    t?: (key: string) => string;
  },
): string {
  return formatAntigravityVariantLabel(model, { ...options, includeEffort: true })
    ?? getModelDisplayName(model, options.metadata);
}
