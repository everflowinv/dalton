import type { Automation } from '@/types/automation';

/**
 * True when the API returned non-empty Dalton notify route targets for this automation.
 */
export function hasDaltonNotifyRouteTargets(
  automation?: Pick<Automation, 'dalton_notify_route_targets'> | null,
): boolean {
  const targets = automation?.dalton_notify_route_targets;
  return (
    Array.isArray(targets) &&
    targets.some((target) => typeof target === 'string' && target.trim().length > 0)
  );
}

/**
 * True when an automation's notifications are managed via Dalton notify settings:
 * the server classified it into a built-in notify category (`dalton_notify_category`
 * other than `custom`), or it is a custom task with active Dalton notify routes.
 */
export function isDaltonNotifyManagedTask(
  automation?: Pick<Automation, 'dalton_notify_category' | 'dalton_notify_route_targets'> | null,
): boolean {
  const category = automation?.dalton_notify_category;
  return (!!category && category !== 'custom') || hasDaltonNotifyRouteTargets(automation);
}

export interface TargetDisplayItem {
  target: string;
  label: string;
  /** Distinguishing raw target ID, set only when distinct targets share the same display label. */
  secondaryText?: string;
}

/**
 * Resolve display labels for a list of push targets and attach the raw target ID
 * as `secondaryText` only when two or more distinct targets share the same display
 * label (and the label does not already contain the target ID).
 */
export function resolveTargetDisplayItems(
  targets: readonly string[],
  getLabel: (target: string) => string,
  contextTargets: readonly string[] = targets,
): TargetDisplayItem[] {
  const targetsByLabel = new Map<string, Set<string>>();
  for (const tgt of contextTargets) {
    const label = getLabel(tgt);
    let group = targetsByLabel.get(label);
    if (!group) {
      group = new Set<string>();
      targetsByLabel.set(label, group);
    }
    group.add(tgt);
  }

  return targets.map((target) => {
    const label = getLabel(target);
    const isDuplicateLabel = (targetsByLabel.get(label)?.size ?? 0) > 1;
    const needsSecondary = isDuplicateLabel && label !== target && !label.includes(target);
    return {
      target,
      label,
      secondaryText: needsSecondary ? target : undefined,
    };
  });
}
