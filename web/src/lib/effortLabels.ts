/**
 * The words for an effort level, apart from the rest of the tuning vocabulary
 * (`modelTuning.ts`) because these read only the main catalog: a surface that
 * names a level, such as a hand-off's approval card on a shared chat, imports
 * them without loading the Settings copy.
 */
export const EFFORT_LABELS: Record<string, string> = {
  none: 'chat.modelSelector.effortNone',
  minimal: 'chat.modelSelector.effortMinimal',
  low: 'chat.modelSelector.effortLow',
  medium: 'chat.modelSelector.effortMedium',
  high: 'chat.modelSelector.effortHigh',
  xhigh: 'chat.modelSelector.effortXhigh',
  max: 'chat.modelSelector.effortMax',
  // Not a rung: offered beside the ladder (`reasoning_persistent`), and kept
  // out of `EFFORT_ORDER`, so nothing draws or clamps it as one.
  persistent: 'chat.modelSelector.effortPersistent',
};

/** The level that runs a turn for up to a day instead of to a fixed depth. */
export const PERSISTENT = 'persistent';

/** Weakest first — the order a ladder is drawn in, whatever subset a model honors. */
export const EFFORT_ORDER: readonly string[] = [
  'none',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
];

/** The trigger pill and its measure twin must render the same string, so both
 *  resolve the label through here rather than building the key by hand. */
export function effortLabelFor(t: (key: string) => string, level: string | null): string | null {
  return level && EFFORT_LABELS[level] ? t(EFFORT_LABELS[level]) : null;
}

/**
 * The level a model actually runs when asked for one it does not offer.
 *
 * Mirrors `clamp_reasoning_effort` in `src/llms/model_spec.py`: step down to
 * the nearest level the model honors, or up to its lowest when the request is
 * under its floor. Both the composer pill and the settings matrix name the
 * inherited level, and a label that disagrees with what the server runs is
 * worse than none.
 *
 * DALTON-HOOK(antigravity-series): kept beside EFFORT_ORDER so entry code stays off modelTuning.ts
 */
export function resolveEffort(requested: string, offered: readonly string[]): string | null {
  if (offered.length === 0) return null;
  if (offered.includes(requested)) return requested;
  const ceiling = EFFORT_ORDER.indexOf(requested);
  if (ceiling < 0) return null;
  const ladder = EFFORT_ORDER.filter((lv) => offered.includes(lv));
  const atOrBelow = ladder.filter((lv) => EFFORT_ORDER.indexOf(lv) <= ceiling);
  return atOrBelow.length > 0 ? atOrBelow[atOrBelow.length - 1] : ladder[0];
}
