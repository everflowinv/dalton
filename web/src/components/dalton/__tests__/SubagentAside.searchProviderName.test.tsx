import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import i18n from '@/i18n';
import { ToolsBlock, type SubagentModels } from '@/pages/Plugins/components/subagents/SubagentAside';
import type { SubagentsResponse, SubagentView } from '@/pages/ChatAgent/utils/api';

vi.mock('@/hooks/useSearchTierAllows', () => ({
  useSearchTierAllows: () => () => true,
}));

const VIEW: SubagentView = {
  name: 'research-scout',
  description: 'Tracks breaking news',
  instructions: 'Find news.',
  kind: 'base',
  source: 'builtin',
  plugin: null,
  enabled: true,
  edited: true,
  user_fields: ['search_provider', 'search_depth'],
  model: null,
  effort: null,
  tools: ['web'],
  search_provider: 'tavily',
  search_depth: 'deep',
  connectors: false,
  brokerages: 'off',
  memory: false,
  preferred_connectors: [],
  preferred_skills: [],
  available_to: ['analyst'],
  problems: [
    { code: 'search_unavailable', detail: 'tavily' },
    { code: 'depth_not_offered', detail: 'serper' },
  ],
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
    search_provider: null,
    search_depth: null,
    connectors: false,
    brokerages: 'off',
    memory: false,
    preferred_connectors: [],
    preferred_skills: [],
    enabled: true,
  },
};

const DATA: SubagentsResponse = {
  subagents: [VIEW],
  main: {
    model: null,
    effort: null,
    search_provider: 'serper',
    search_depth: 'standard',
  },
  connectors: [],
  skills: [],
  brokerages: { connected: false },
  limits: { max_custom: 50, description_max: 200, instructions_max_bytes: 16384 },
};

const MODELS = {
  models: {},
  metadata: {},
  searchProviders: {},
  rawApiResponse: {
    search_providers: {},
    search_provider_names: {
      tavily: 'Tavily',
      serper: 'Serper',
      gemini_grounding: 'Gemini Grounding',
    },
  },
} as unknown as SubagentModels;

describe('SubagentAside SearchSettings display names', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  afterEach(async () => {
    await i18n.changeLanguage('en-US');
  });

  it('uses readable display names for unavailable saved provider, default option, yours row, and depth hint', () => {
    render(<ToolsBlock view={VIEW} data={DATA} models={MODELS} write={vi.fn()} />);

    const providerSelect = screen.getByRole('combobox', { name: '搜索引擎' });
    const options = within(providerSelect).getAllByRole('option');
    const optionTexts = options.map((o) => o.textContent);

    // Default option ("与你的相同") uses the resolved name for main.search_provider
    expect(optionTexts[0]).toBe('与你的相同（Serper）');
    expect(optionTexts[0]).not.toMatch(/\bserper\b/);

    // Saved but unavailable provider option shows readable name + unavailable suffix
    const unavailableOption = optionTexts.find((text) => text?.includes('不可用'));
    expect(unavailableOption).toBe('Tavily（不可用）');
    expect(unavailableOption).not.toMatch(/\btavily\b/);

    // Bottom "你的设置" row shows readable name
    const yoursRow = screen.getByText(/你的设置：/);
    expect(yoursRow.textContent).toContain('Serper');
    expect(yoursRow.textContent).not.toMatch(/\bserper\b/);

    // Depth-not-offered hint shows readable name
    const depthHint = screen.getByText(/不提供该深度/);
    expect(depthHint.textContent).toContain('Serper');
    expect(depthHint.textContent).not.toMatch(/\bserper\b/);
  });
});
