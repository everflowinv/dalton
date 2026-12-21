import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import '@/i18n';
import { createTestQueryClient } from '@/test/utils';
import { SubagentsList } from '@/pages/Plugins/components/subagents/SubagentsList';
import type { SubagentView } from '@/pages/ChatAgent/utils/api';

const subagentRow: SubagentView = {
  name: 'news-scout',
  description: 'Tracks breaking news',
  instructions: 'Find news.',
  kind: 'base',
  source: 'builtin',
  plugin: null,
  enabled: true,
  edited: false,
  user_fields: [],
  model: null,
  effort: null,
  tools: ['web'],
  search_provider: 'serper',
  search_depth: 'deep',
  connectors: false,
  brokerages: 'off',
  memory: false,
  preferred_connectors: [],
  preferred_skills: [],
  available_to: ['analyst'],
  // Backend emits `depth_not_offered` when a saved depth (e.g. `deep`) is not offered by `serper`.
  problems: [{ code: 'depth_not_offered', detail: 'serper' }],
  updated_by: null,
  updated_thread_id: null,
  updated_thread_title: null,
  updated_at: null,
  file: null,
  version: 'v1',
  base: {
    model: null,
    effort: null,
    tools: ['web'],
    search_provider: 'serper',
    search_depth: 'deep',
    connectors: false,
    brokerages: 'off',
    memory: false,
    preferred_connectors: [],
    preferred_skills: [],
    enabled: true,
  },
};

vi.mock('@/hooks/useSubagents', () => ({
  invalidateSubagents: vi.fn(),
  sendSubagentEdit: vi.fn(),
  useDeleteSubagent: () => ({ mutate: vi.fn(), isPending: false }),
  usePatchSubagent: () => ({ mutate: vi.fn(), isPending: false }),
  useSubagents: () => ({
    data: {
      subagents: [subagentRow],
      main: { model: null, effort: null, search_provider: 'serper', search_depth: 'standard' },
      counts: { total: 1, custom: 0 },
    },
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock('@/hooks/usePlugins', () => ({
  usePlugins: () => ({ data: { plugins: [] }, isLoading: false }),
}));

vi.mock('@/hooks/useAllModels', () => ({
  useAllModels: () => ({
    models: {},
    slotModels: {},
    metadata: {},
    rawModels: {},
    payers: {},
    keylessModels: new Set(),
    lockedModels: {},
    offPlanModels: new Set(),
    platform: null,
    systemDefaults: null,
    customModels: [],
    validModelNames: new Set(),
    catalogModelNames: new Set(),
    cannotRun: () => false,
    compactionProfiles: null,
    // Unconfigured provider is filtered out of searchProviders...
    searchProviders: {},
    taskCostBaseline: null,
    // ...but its readable display name still comes from the manifest map.
    rawApiResponse: {
      search_providers: {},
      search_provider_names: { serper: 'Serper' },
    },
    isLoading: false,
    unread: false,
    listedProviders: [],
  }),
}));

vi.mock('@/hooks/useHomeWorkspace', () => ({
  resolveChatWorkspace: () => null,
}));

vi.mock('@/pages/Plugins/hooks/useCatalogPlugins', () => ({
  useCatalogPlugins: () => [],
}));

vi.mock('@/pages/Plugins/hooks/useSectionNav', () => ({
  useSectionNav: () => ({ openDetail: vi.fn() }),
}));

vi.mock('@/pages/Plugins/hooks/useAddIntent', () => ({
  useAddIntent: () => undefined,
}));

describe('SubagentsList unconfigured search provider display name', () => {
  it('displays the manifest display_name instead of internal slug when provider is filtered out of searchProviders', () => {
    render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter initialEntries={['/plugins?section=subagents']}>
          <SubagentsList />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const status = screen.getByText(/Serper/);
    expect(status).toBeInTheDocument();
    expect(status.textContent).not.toMatch(/\bserper\b/);
  });
});
