import { describe, expect, it } from 'vitest';
import { searchProviderDisplayName } from '@/lib/dalton/searchProviderDisplayName';

describe('searchProviderDisplayName', () => {
  it('prefers the available searchProviders catalog display_name', () => {
    const models = {
      searchProviders: {
        tavily: {
          display_name: 'Tavily Live',
          min_tier: 0,
          default_depth: 'standard',
          depths: [],
        },
      },
      rawApiResponse: {
        search_provider_names: { tavily: 'Tavily Manifest' },
      },
    };
    expect(searchProviderDisplayName(models, 'tavily')).toBe('Tavily Live');
  });

  it('falls back to rawApiResponse.search_provider_names when filtered out of searchProviders', () => {
    const models = {
      searchProviders: {},
      rawApiResponse: {
        search_provider_names: {
          serper: 'Serper',
          gemini_grounding: 'Gemini Grounding',
        },
      },
    };
    expect(searchProviderDisplayName(models, 'serper')).toBe('Serper');
    expect(searchProviderDisplayName(models, 'gemini_grounding')).toBe('Gemini Grounding');
  });

  it('falls back to the raw internal slug when neither catalog nor name map has the provider', () => {
    expect(searchProviderDisplayName({ searchProviders: {}, rawApiResponse: null }, 'unknown_engine')).toBe(
      'unknown_engine',
    );
    expect(searchProviderDisplayName({}, 'legacy_search')).toBe('legacy_search');
  });
});
