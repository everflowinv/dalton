import type { ModelsResponse } from '@/api/model';
import type { SearchProviderCatalog } from '@/hooks/useAllModels';

export interface SearchProviderNameSource {
  searchProviders?: SearchProviderCatalog | null;
  rawApiResponse?: Pick<ModelsResponse, 'search_provider_names'> | null;
}

/**
 * Resolve a search provider's readable display name:
 * 1. Available runtime catalog (`models.searchProviders?.[name]?.display_name`)
 * 2. Static declaration name map (`models.rawApiResponse?.search_provider_names?.[name]`)
 * 3. Internal slug (`name`)
 */
export function searchProviderDisplayName(
  models: SearchProviderNameSource,
  name: string,
): string {
  return (
    models.searchProviders?.[name]?.display_name ??
    models.rawApiResponse?.search_provider_names?.[name] ??
    name
  );
}
