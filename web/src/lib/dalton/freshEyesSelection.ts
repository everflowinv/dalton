import type { ModelRowStatus } from '@/components/ui/chat-input.modelPicker';
import type { ModelMetadataEntry } from '@/hooks/useFilteredModels';
import { isClaudeCodeModel } from '@/lib/claudeCode';
import type { ModelGroup } from '@/lib/modelGroups';
import { resolveTuning } from '@/lib/modelTuning';

export const FRESH_EYES_PREF_KEY = 'fresh_eyes';

export interface FreshEyesPreference {
  model_name: string;
  reasoning_effort: string | null;
}

export interface FreshEyesModelDefault {
  modelName: string | null;
  reasoningEffort: string | null;
  source: 'saved' | 'different_vendor' | 'none';
}

export function readFreshEyesPreference(raw: unknown): FreshEyesPreference | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const rec = raw as { model_name?: unknown; reasoning_effort?: unknown };
  if (typeof rec.model_name !== 'string' || !rec.model_name.trim()) return null;
  return {
    model_name: rec.model_name.trim(),
    reasoning_effort:
      typeof rec.reasoning_effort === 'string' && rec.reasoning_effort.trim()
        ? rec.reasoning_effort.trim()
        : null,
  };
}

/** Drop Claude Code models when the deployment cannot run them off-computer. */
export function filterClaudeCodeGroups(
  groups: readonly ModelGroup[],
  metadata: Record<string, ModelMetadataEntry | undefined>,
  claudeCodeAvailable: boolean,
): ModelGroup[] {
  if (claudeCodeAvailable) return [...groups];
  const out: ModelGroup[] = [];
  for (const group of groups) {
    const connections = group.connections
      .map((conn) => ({
        ...conn,
        models: conn.models.filter((m) => !isClaudeCodeModel(metadata[m])),
      }))
      .filter((conn) => conn.models.length > 0);
    if (connections.length > 0) {
      out.push({ ...group, connections });
    }
  }
  return out;
}

export function defaultReasoningEffortFor(
  metadata: Record<string, ModelMetadataEntry | undefined>,
  modelName: string | null,
): string | null {
  if (!modelName) return null;
  const meta = metadata[modelName];
  if (!meta) return null;
  return resolveTuning({}, {}, meta).inherited.reasoning_effort ?? null;
}

function isModelUsable(
  modelName: string,
  metadata: Record<string, ModelMetadataEntry | undefined>,
  claudeCodeAvailable: boolean,
  rowStatus: (model: string, now: number) => ModelRowStatus,
  now: number,
): boolean {
  if (!claudeCodeAvailable && isClaudeCodeModel(metadata[modelName])) return false;
  return !('unavailable' in rowStatus(modelName, now));
}

function vendorGroupIdOf(groups: readonly ModelGroup[], modelName: string | null | undefined): string | null {
  if (!modelName) return null;
  for (const group of groups) {
    for (const conn of group.connections) {
      if (conn.models.includes(modelName)) return group.id;
    }
  }
  return null;
}

/**
 * Default model & reasoning effort for the independent answer popover:
 * 1. Saved preference (`user_preferences.other_preference.fresh_eyes`), when still available.
 * 2. First available model from a DIFFERENT vendor group than `turnModelId`, with its default effort.
 * 3. Blank (`null`) when no different-vendor available model exists.
 */
export function pickDefaultFreshEyesModel({
  saved,
  turnModelId,
  groups,
  metadata,
  claudeCodeAvailable,
  rowStatus,
  now = Date.now(),
}: {
  saved: FreshEyesPreference | null;
  turnModelId: string | null | undefined;
  groups: readonly ModelGroup[];
  metadata: Record<string, ModelMetadataEntry | undefined>;
  claudeCodeAvailable: boolean;
  rowStatus: (model: string, now: number) => ModelRowStatus;
  now?: number;
}): FreshEyesModelDefault {
  const visibleGroups = filterClaudeCodeGroups(groups, metadata, claudeCodeAvailable);
  const allVisibleModels = new Set<string>();
  for (const g of visibleGroups) {
    for (const c of g.connections) for (const m of c.models) allVisibleModels.add(m);
  }

  if (
    saved &&
    allVisibleModels.has(saved.model_name) &&
    isModelUsable(saved.model_name, metadata, claudeCodeAvailable, rowStatus, now)
  ) {
    const meta = metadata[saved.model_name];
    const offered = meta?.reasoning_efforts ?? [];
    const savedEffortValid =
      saved.reasoning_effort !== null &&
      (offered.length === 0 || offered.includes(saved.reasoning_effort));
    const effort = savedEffortValid
      ? saved.reasoning_effort
      : defaultReasoningEffortFor(metadata, saved.model_name);
    return {
      modelName: saved.model_name,
      reasoningEffort: effort,
      source: 'saved',
    };
  }

  const turnGroupId = vendorGroupIdOf(groups, turnModelId);
  for (const group of visibleGroups) {
    if (turnGroupId !== null && group.id === turnGroupId) continue;
    for (const conn of group.connections) {
      for (const model of conn.models) {
        if (isModelUsable(model, metadata, claudeCodeAvailable, rowStatus, now)) {
          return {
            modelName: model,
            reasoningEffort: defaultReasoningEffortFor(metadata, model),
            source: 'different_vendor',
          };
        }
      }
    }
  }

  return { modelName: null, reasoningEffort: null, source: 'none' };
}
