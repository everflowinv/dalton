/**
 * Shared Antigravity series selection, recent-list deduplication, and handoff
 * approval/picker helpers for both `ChatInput` and `HandoffModelPicker` /
 * `HandoffApproval`.
 *
 * Single source of truth for:
 * - selectable effort tiers (`menuReasoningEfforts`, empty when <= 1 tier remains)
 * - read-only single-tier state (`readOnlyEffort`)
 * - default effort tier & effort-to-variant key mapping
 * - favorite/recent deduplication across sibling variants in the same series
 * - handoff confirmation card display & approval override alignment
 */

import { useLayoutEffect, type MutableRefObject } from 'react';
import type { TFunction } from 'i18next';
import type { CustomModelEntry } from '@/components/model/types';
import { getModelDisplayName } from '@/components/ui/chat-input.helpers';
import type { ModelTuning } from '@/components/ui/chat-input.modelTuning';
import type { ModelMetadataEntry } from '@/hooks/useFilteredModels';
import {
  inspectSavedAntigravityModel,
  sameAntigravitySeries,
  type AntigravitySeriesCatalog,
  type InspectAntigravityOptions,
  type SavedAntigravityMatch,
  type SelectableAntigravitySeries,
} from '@/lib/antigravitySeries';
import { effortLabelFor } from '@/lib/effortLabels';
import { effortOptions } from '@/lib/modelTuning';
import type { HandoffOverrides } from '@/types/api';

export interface AntigravitySeriesSelectionInput extends InspectAntigravityOptions {
  selectableSeries?: readonly SelectableAntigravitySeries[];
}

export interface AntigravitySeriesSelection {
  match: SavedAntigravityMatch;
  selectable: SelectableAntigravitySeries | null;
  displayName: string;
  effort: string | null;
  defaultEffort: string;
  /** Selectable tiers for the effort menu (empty when <= 1 tier remains). */
  menuReasoningEfforts: string[];
  /** True when a multi-effort series has <= 1 selectable tier (render read-only). */
  readOnlyEffort: boolean;
  /** Map an effort tier back to its Antigravity variant model key. */
  resolveVariantKey: (effort: string | null) => string | null;
}

export function resolveAntigravitySeriesSelection(
  model: string | null | undefined,
  options: AntigravitySeriesSelectionInput,
): AntigravitySeriesSelection | null {
  const { seriesCatalog, selectableSeries, rawMetadata, customModels } = options;
  const match = inspectSavedAntigravityModel(model, {
    seriesCatalog,
    rawMetadata,
    customModels,
  });
  if (!match) return null;

  const selectable = selectableSeries?.find(
    (entry) => entry.seriesId === match.series.series_id,
  ) ?? null;
  const seriesEfforts = effortOptions(selectable?.efforts ?? [], match.effort);
  const defaultEffort = selectable?.defaultEffort ?? match.series.default_effort;
  const isMultiEffortSeries = Object.keys(match.series.variants).length > 1;
  const menuReasoningEfforts = seriesEfforts.length > 1 ? seriesEfforts : [];
  const readOnlyEffort = isMultiEffortSeries && seriesEfforts.length <= 1 && Boolean(match.effort);

  return {
    match,
    selectable,
    displayName: match.displayName,
    effort: match.effort,
    defaultEffort,
    menuReasoningEfforts,
    readOnlyEffort,
    resolveVariantKey: (effort: string | null) => {
      if (!effort) return null;
      return selectable?.variants[effort] ?? match.series.variants[effort] ?? null;
    },
  };
}

export function dedupeRecentByAntigravitySeries(
  recent: readonly string[],
  favorites: readonly string[],
  options: InspectAntigravityOptions,
): string[] {
  return recent.filter((model) => !favorites.some(
    (fav) => fav === model || sameAntigravitySeries(model, fav, options),
  ));
}

export function buildHandoffApprovalOverrides(
  proposal: { model?: string | null; effort?: string | null },
  model: string,
  effort: string,
  answers: HandoffOverrides | undefined,
  isAntigravityVariant: boolean,
): HandoffOverrides {
  // When the displayed model is a built-in Antigravity variant, its effort is
  // encoded in the variant key; clear any conflicting proposal effort on submit
  // so direct approval runs the tier shown on the card.
  const effectiveEffort = isAntigravityVariant ? '' : effort;
  return {
    ...answers,
    ...(model !== (proposal.model ?? '') ? { model } : {}),
    ...(effectiveEffort !== (proposal.effort ?? '') ? { effort: effectiveEffort } : {}),
  };
}

export interface HandoffAntigravityInput {
  current: string | null;
  model: string;
  inherited: string | null;
  inheritLabel: string;
  levels: readonly string[];
  effort: string;
  levelLabel: string;
  t: TFunction;
  metadata: Record<string, ModelMetadataEntry>;
  favorites: readonly string[];
  validModelNames: ReadonlySet<string>;
  seriesCatalog?: AntigravitySeriesCatalog;
  selectableSeries?: readonly SelectableAntigravitySeries[];
  rawMetadata?: Record<string, ModelMetadataEntry>;
  customModels?: readonly CustomModelEntry[];
  onModelChange: (model: string) => void;
  onEffortChange: (effort: string) => void;
  standardTuning: ModelTuning;
}

export interface HandoffAntigravityView {
  isAntigravity: boolean;
  displayName: string;
  seriesEffort: string | null;
  displayLevelLabel: string;
  showLevel: boolean;
  recent: string[];
  onPick: (nextModel: string) => void;
  tuning: ModelTuning;
}

export function resolveHandoffAntigravity(input: HandoffAntigravityInput): HandoffAntigravityView {
  const {
    current,
    model,
    inherited,
    inheritLabel,
    levels,
    effort,
    levelLabel,
    t,
    metadata,
    favorites,
    validModelNames,
    seriesCatalog,
    selectableSeries,
    rawMetadata,
    customModels,
    onModelChange,
    onEffortChange,
    standardTuning,
  } = input;

  const seriesOpts: InspectAntigravityOptions = {
    seriesCatalog,
    rawMetadata: rawMetadata ?? metadata,
    customModels,
  };
  const selection = resolveAntigravitySeriesSelection(current, {
    ...seriesOpts,
    selectableSeries,
  });

  const baseRecent = model && validModelNames.has(model) ? [model] : [];
  const recent = dedupeRecentByAntigravitySeries(baseRecent, favorites, seriesOpts);

  const onPick = (nextModel: string) => {
    onModelChange(nextModel);
    const effectiveNext = nextModel || inherited;
    if (inspectSavedAntigravityModel(effectiveNext, seriesOpts)) {
      onEffortChange('');
    }
  };

  if (!selection) {
    return {
      isAntigravity: false,
      displayName: current ? getModelDisplayName(current, metadata) : inheritLabel,
      seriesEffort: null,
      displayLevelLabel: levelLabel,
      showLevel: levels.length > 0 || Boolean(effort),
      recent,
      onPick,
      tuning: standardTuning,
    };
  }

  const displayLevelLabel = selection.effort
    ? t('chatView:chat.analystCard.atEffort', { effort: effortLabelFor(t, selection.effort) ?? selection.effort })
    : levelLabel;

  return {
    isAntigravity: true,
    displayName: selection.displayName,
    seriesEffort: selection.effort,
    displayLevelLabel,
    showLevel: levels.length > 0 || Boolean(effort) || Boolean(selection.effort),
    recent,
    onPick,
    tuning: {
      fastMode: null,
      reasoningEffort: selection.effort,
      defaultEffort: selection.defaultEffort,
      reasoningEfforts: selection.menuReasoningEfforts,
      exactEffort: true,
      readOnlyEffort: selection.readOnlyEffort,
      onReasoningEffortChange: (next) => {
        const targetKey = selection.resolveVariantKey(next);
        if (targetKey) {
          onModelChange(targetKey);
          onEffortChange('');
        }
      },
    },
  };
}

export function useHandoffAntigravity(
  input: HandoffAntigravityInput & {
    hasGroups: boolean;
    isAntigravityRef?: MutableRefObject<boolean>;
  },
): HandoffAntigravityView {
  const view = resolveHandoffAntigravity(input);
  const activeAntigravity = input.hasGroups && view.isAntigravity;
  useLayoutEffect(() => {
    if (input.isAntigravityRef) {
      input.isAntigravityRef.current = activeAntigravity;
    }
  }, [input.isAntigravityRef, activeAntigravity]);
  return view;
}
