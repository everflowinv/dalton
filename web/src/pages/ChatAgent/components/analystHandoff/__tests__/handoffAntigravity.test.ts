import { describe, expect, it, vi } from 'vitest';
import type { TFunction } from 'i18next';
import {
  buildHandoffApprovalOverrides,
  dedupeRecentByAntigravitySeries,
  resolveAntigravitySeriesSelection,
  resolveHandoffAntigravity,
} from '@/lib/dalton/antigravityPicker';
import { buildSeriesCatalog, type SelectableAntigravitySeries } from '@/lib/antigravitySeries';
import type { AntigravitySeriesEntry } from '@/api/model';
import type { ModelMetadataEntry } from '@/hooks/useFilteredModels';

const NEON_SERIES: AntigravitySeriesEntry = {
  series_id: 'gemini-4-neon',
  series_prefix: 'gemini-4-neon',
  provider: 'antigravity-oauth',
  display_name: 'Gemini 4 Neon',
  qualified_display_name: 'Gemini 4 Neon',
  default_effort: 'high',
  default_model: 'gemini-4-neon-high-oauth',
  efforts: ['low', 'high'],
  variants: {
    low: 'gemini-4-neon-low-oauth',
    high: 'gemini-4-neon-high-oauth',
  },
};

const SERIES_CATALOG = buildSeriesCatalog([NEON_SERIES]);

const SELECTABLE_SERIES: SelectableAntigravitySeries[] = [
  {
    seriesId: 'gemini-4-neon',
    series: NEON_SERIES,
    displayName: 'Gemini 4 Neon',
    qualifiedDisplayName: 'Gemini 4 Neon',
    efforts: ['low', 'high'],
    variants: {
      low: 'gemini-4-neon-low-oauth',
      high: 'gemini-4-neon-high-oauth',
    },
    defaultEffort: 'high',
    defaultVariantKey: 'gemini-4-neon-high-oauth',
  },
];

const METADATA: Record<string, ModelMetadataEntry> = {
  'gemini-4-neon-low-oauth': {
    provider: 'antigravity-oauth',
    display_name: 'Gemini 4 Neon · Low',
    reasoning_efforts: [],
  },
  'gemini-4-neon-high-oauth': {
    provider: 'antigravity-oauth',
    display_name: 'Gemini 4 Neon · High',
    reasoning_efforts: [],
  },
  'gpt-6.2-sol': {
    provider: 'openai',
    display_name: 'GPT-6.2 Sol',
    reasoning_efforts: ['low', 'medium', 'high'],
  },
};

const mockT = ((key: string, opts?: Record<string, unknown>) =>
  opts?.effort ? `${key}:${String(opts.effort)}` : key) as unknown as TFunction;

describe('antigravityPicker (shared ChatInput & HandoffModelPicker rules)', () => {
  it('displays series name + variant effort and switches Antigravity variants without losing tier', () => {
    const onModelChange = vi.fn();
    const onEffortChange = vi.fn();
    const view = resolveHandoffAntigravity({
      current: 'gemini-4-neon-low-oauth',
      model: 'gemini-4-neon-low-oauth',
      inherited: 'gpt-6.2-sol',
      inheritLabel: "Use thread's model",
      levels: [],
      effort: '',
      levelLabel: 'defaultEffort',
      t: mockT,
      metadata: METADATA,
      favorites: [],
      validModelNames: new Set(Object.keys(METADATA)),
      seriesCatalog: SERIES_CATALOG,
      selectableSeries: SELECTABLE_SERIES,
      rawMetadata: METADATA,
      customModels: [],
      onModelChange,
      onEffortChange,
      standardTuning: {
        fastMode: null,
        reasoningEffort: null,
        defaultEffort: null,
        onReasoningEffortChange: vi.fn(),
      },
    });

    expect(view.isAntigravity).toBe(true);
    expect(view.displayName).toBe('Gemini 4 Neon');
    expect(view.seriesEffort).toBe('low');
    expect(view.showLevel).toBe(true);
    expect(view.tuning.reasoningEffort).toBe('low');
    expect(view.tuning.reasoningEfforts).toEqual(['low', 'high']);
    expect(view.tuning.exactEffort).toBe(true);
    expect(view.tuning.readOnlyEffort).toBe(false);

    // Switching effort tier switches to the matching Antigravity variant key and clears standard effort.
    view.tuning.onReasoningEffortChange('high');
    expect(onModelChange).toHaveBeenCalledWith('gemini-4-neon-high-oauth');
    expect(onEffortChange).toHaveBeenCalledWith('');
  });

  it('passes empty reasoningEfforts and readOnlyEffort=true when only one tier remains (matches ChatInput)', () => {
    const singleTierSelectable: SelectableAntigravitySeries[] = [
      {
        ...SELECTABLE_SERIES[0],
        efforts: ['low'],
        variants: { low: 'gemini-4-neon-low-oauth' },
        defaultEffort: 'low',
        defaultVariantKey: 'gemini-4-neon-low-oauth',
      },
    ];
    const selection = resolveAntigravitySeriesSelection('gemini-4-neon-low-oauth', {
      seriesCatalog: SERIES_CATALOG,
      selectableSeries: singleTierSelectable,
      rawMetadata: METADATA,
      customModels: [],
    });
    expect(selection?.menuReasoningEfforts).toEqual([]);
    expect(selection?.readOnlyEffort).toBe(true);

    const view = resolveHandoffAntigravity({
      current: 'gemini-4-neon-low-oauth',
      model: 'gemini-4-neon-low-oauth',
      inherited: null,
      inheritLabel: 'Use default model',
      levels: [],
      effort: '',
      levelLabel: 'defaultEffort',
      t: mockT,
      metadata: METADATA,
      favorites: [],
      validModelNames: new Set(Object.keys(METADATA)),
      seriesCatalog: SERIES_CATALOG,
      selectableSeries: singleTierSelectable,
      rawMetadata: METADATA,
      customModels: [],
      onModelChange: vi.fn(),
      onEffortChange: vi.fn(),
      standardTuning: {
        fastMode: null,
        reasoningEffort: null,
        defaultEffort: null,
        onReasoningEffortChange: vi.fn(),
      },
    });
    expect(view.tuning.reasoningEfforts).toEqual([]);
    expect(view.tuning.readOnlyEffort).toBe(true);
  });

  it('clears stale standard effort when switching from a standard model to an Antigravity variant', () => {
    const onModelChange = vi.fn();
    const onEffortChange = vi.fn();
    const view = resolveHandoffAntigravity({
      current: 'gpt-6.2-sol',
      model: 'gpt-6.2-sol',
      inherited: null,
      inheritLabel: 'Use default model',
      levels: ['low', 'medium', 'high'],
      effort: 'high',
      levelLabel: 'atEffort:high',
      t: mockT,
      metadata: METADATA,
      favorites: ['gemini-4-neon-high-oauth'],
      validModelNames: new Set(Object.keys(METADATA)),
      seriesCatalog: SERIES_CATALOG,
      selectableSeries: SELECTABLE_SERIES,
      rawMetadata: METADATA,
      customModels: [],
      onModelChange,
      onEffortChange,
      standardTuning: {
        fastMode: null,
        reasoningEffort: 'high',
        defaultEffort: 'medium',
        onReasoningEffortChange: vi.fn(),
      },
    });

    expect(view.isAntigravity).toBe(false);
    view.onPick('gemini-4-neon-low-oauth');
    expect(onModelChange).toHaveBeenCalledWith('gemini-4-neon-low-oauth');
    expect(onEffortChange).toHaveBeenCalledWith('');
  });

  it('deduplicates recent models against favorite Antigravity sibling variants', () => {
    const deduped = dedupeRecentByAntigravitySeries(
      ['gemini-4-neon-low-oauth', 'gpt-6.2-sol'],
      ['gemini-4-neon-high-oauth'],
      { seriesCatalog: SERIES_CATALOG, rawMetadata: METADATA, customModels: [] },
    );
    expect(deduped).toEqual(['gpt-6.2-sol']);
  });

  it('buildHandoffApprovalOverrides clears conflicting proposal effort when an Antigravity variant is displayed', () => {
    expect(
      buildHandoffApprovalOverrides(
        { model: 'gemini-4-neon-low-oauth', effort: 'high' },
        'gemini-4-neon-low-oauth',
        'high',
        { report_back: true },
        true,
      ),
    ).toEqual({ report_back: true, effort: '' });

    // Without conflicting proposal effort, no spurious effort override is emitted.
    expect(
      buildHandoffApprovalOverrides(
        { model: 'gemini-4-neon-low-oauth' },
        'gemini-4-neon-low-oauth',
        '',
        { report_back: true },
        true,
      ),
    ).toEqual({ report_back: true });

    // For a standard model, unchanged proposal effort is preserved.
    expect(
      buildHandoffApprovalOverrides(
        { model: 'gemini-4-neon-low-oauth', effort: 'high' },
        'gpt-6.2-sol',
        'high',
        { report_back: true },
        false,
      ),
    ).toEqual({ report_back: true, model: 'gpt-6.2-sol' });
  });
});
