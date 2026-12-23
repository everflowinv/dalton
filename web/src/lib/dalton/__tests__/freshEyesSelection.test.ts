import { describe, expect, it } from 'vitest';
import type { ModelRowStatus } from '@/components/ui/chat-input.modelPicker';
import type { ModelMetadataEntry } from '@/hooks/useFilteredModels';
import type { ModelGroup } from '@/lib/modelGroups';
import {
  filterClaudeCodeGroups,
  pickDefaultFreshEyesModel,
  readFreshEyesPreference,
} from '../freshEyesSelection';

const METADATA: Record<string, ModelMetadataEntry> = {
  'claude-sonnet-4': {
    display_name: 'Claude Sonnet 4',
    provider: 'anthropic',
    reasoning_efforts: ['low', 'medium', 'high'],
    reasoning_effort_default: 'medium',
  },
  'claude-code-sonnet': {
    display_name: 'Claude Code Sonnet',
    provider: 'claude-code',
    sdk: 'claude-code',
    reasoning_efforts: ['medium', 'high'],
    reasoning_effort_default: 'medium',
  },
  'gpt-5': {
    display_name: 'GPT-5',
    provider: 'openai',
    reasoning_efforts: ['low', 'medium', 'high'],
    reasoning_effort_default: 'high',
  },
  'gemini-pro': {
    display_name: 'Gemini Pro',
    provider: 'google',
    reasoning_efforts: ['low', 'high'],
    reasoning_effort_default: 'low',
  },
};

const GROUPS: ModelGroup[] = [
  {
    id: 'anthropic',
    label: 'Anthropic',
    connections: [{ id: 'credits', models: ['claude-sonnet-4', 'claude-code-sonnet'], payer: 'credits' }],
  },
  {
    id: 'openai',
    label: 'OpenAI',
    connections: [{ id: 'credits', models: ['gpt-5'], payer: 'credits' }],
  },
  {
    id: 'google',
    label: 'Google',
    connections: [{ id: 'credits', models: ['gemini-pro'], payer: 'credits' }],
  },
];

const allOk = (): ModelRowStatus => ({});

describe('readFreshEyesPreference', () => {
  it('parses valid objects and rejects malformed values', () => {
    expect(readFreshEyesPreference({ model_name: 'gpt-5', reasoning_effort: 'high' })).toEqual({
      model_name: 'gpt-5',
      reasoning_effort: 'high',
    });
    expect(readFreshEyesPreference({ model_name: 'gpt-5', reasoning_effort: null })).toEqual({
      model_name: 'gpt-5',
      reasoning_effort: null,
    });
    expect(readFreshEyesPreference({ model_name: '  ' })).toBeNull();
    expect(readFreshEyesPreference(null)).toBeNull();
    expect(readFreshEyesPreference(['gpt-5'])).toBeNull();
  });
});

describe('filterClaudeCodeGroups', () => {
  it('removes Claude Code models when unavailable and keeps them when available', () => {
    const filtered = filterClaudeCodeGroups(GROUPS, METADATA, false);
    const models = filtered.flatMap((g) => g.connections.flatMap((c) => c.models));
    expect(models).not.toContain('claude-code-sonnet');
    expect(models).toContain('claude-sonnet-4');

    const unfiltered = filterClaudeCodeGroups(GROUPS, METADATA, true);
    const allModels = unfiltered.flatMap((g) => g.connections.flatMap((c) => c.models));
    expect(allModels).toContain('claude-code-sonnet');
  });

  it('drops groups left empty after filtering out Claude Code models', () => {
    const onlyClaudeCode: ModelGroup[] = [
      { id: 'claude-code', label: 'Claude Code', connections: [{ id: 'sub', models: ['claude-code-sonnet'] }] },
    ];
    expect(filterClaudeCodeGroups(onlyClaudeCode, METADATA, false)).toEqual([]);
  });
});

describe('pickDefaultFreshEyesModel', () => {
  it('uses saved preference when model is still available and effort is supported', () => {
    const picked = pickDefaultFreshEyesModel({
      saved: { model_name: 'gemini-pro', reasoning_effort: 'high' },
      turnModelId: 'claude-sonnet-4',
      groups: GROUPS,
      metadata: METADATA,
      claudeCodeAvailable: false,
      rowStatus: allOk,
    });
    expect(picked).toEqual({
      modelName: 'gemini-pro',
      reasoningEffort: 'high',
      source: 'saved',
    });
  });

  it('falls back to model default effort when saved effort is no longer supported', () => {
    const picked = pickDefaultFreshEyesModel({
      saved: { model_name: 'gemini-pro', reasoning_effort: 'medium' },
      turnModelId: 'claude-sonnet-4',
      groups: GROUPS,
      metadata: METADATA,
      claudeCodeAvailable: false,
      rowStatus: allOk,
    });
    expect(picked).toEqual({
      modelName: 'gemini-pro',
      reasoningEffort: 'low',
      source: 'saved',
    });
  });

  it('ignores saved preference when unavailable or Claude Code is disabled', () => {
    const pickedUnavailable = pickDefaultFreshEyesModel({
      saved: { model_name: 'gpt-5', reasoning_effort: 'low' },
      turnModelId: 'claude-sonnet-4',
      groups: GROUPS,
      metadata: METADATA,
      claudeCodeAvailable: false,
      rowStatus: (m): ModelRowStatus => (m === 'gpt-5' ? { unavailable: 'disabled' } : {}),
    });
    expect(pickedUnavailable).toEqual({
      modelName: 'gemini-pro',
      reasoningEffort: 'low',
      source: 'different_vendor',
    });

    const pickedClaudeCode = pickDefaultFreshEyesModel({
      saved: { model_name: 'claude-code-sonnet', reasoning_effort: 'high' },
      turnModelId: 'claude-sonnet-4',
      groups: GROUPS,
      metadata: METADATA,
      claudeCodeAvailable: false,
      rowStatus: allOk,
    });
    expect(pickedClaudeCode).toEqual({
      modelName: 'gpt-5',
      reasoningEffort: 'high',
      source: 'different_vendor',
    });
  });

  it('picks first available model from a different vendor with its default effort when no preference exists', () => {
    const picked = pickDefaultFreshEyesModel({
      saved: null,
      turnModelId: 'claude-sonnet-4',
      groups: GROUPS,
      metadata: METADATA,
      claudeCodeAvailable: true,
      rowStatus: allOk,
    });
    expect(picked).toEqual({
      modelName: 'gpt-5',
      reasoningEffort: 'high',
      source: 'different_vendor',
    });
  });

  it('returns null when only same-vendor models are available', () => {
    const sameVendorOnly = GROUPS.slice(0, 1);
    const picked = pickDefaultFreshEyesModel({
      saved: null,
      turnModelId: 'claude-sonnet-4',
      groups: sameVendorOnly,
      metadata: METADATA,
      claudeCodeAvailable: false,
      rowStatus: allOk,
    });
    expect(picked).toEqual({
      modelName: null,
      reasoningEffort: null,
      source: 'none',
    });
  });
});
