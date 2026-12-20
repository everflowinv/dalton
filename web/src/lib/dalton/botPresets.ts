/**
 * Dalton bot preset helpers for the New bot dialog's single chip-row entry.
 *
 * - Base presets whose profile is absent from the server's `GET /bots/options`
 *   (notably `general`, which Dalton omits) are hidden, including while
 *   options are still loading.
 * - Plugin-declared presets (`extensions["ai.dalton"]["bot_presets"]`) are
 *   appended as chip presets carrying their localized name/description, handle,
 *   and optional work/reply styles, leaving `profile` empty (default) and
 *   ignoring suggested default workspaces when applying name suggestions.
 */
import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import {
  useCapabilities,
  type BotPreset as DeclaredBotPreset,
  type BotPresetLocalizedText,
} from '@/hooks/useCapabilities';
import type { BotPreset } from '@/pages/ChatAgent/components/bots/createBot/presets';
import type { BotNameSuggestion, BotOptions, BotReplyStyle, BotWorkStyle } from '@/types/bots';

export interface DaltonPresetMeta {
  name: string;
  handle: string;
  workStyle?: BotWorkStyle;
  replyStyle?: BotReplyStyle;
}

export interface DaltonChipPreset extends BotPreset {
  dalton: DaltonPresetMeta;
}

const DALTON_PRESET_PREFIX = 'dalton-';

export function pickPresetText(map: BotPresetLocalizedText, language: string): string {
  return (language.toLowerCase().startsWith('zh') ? map['zh-CN'] : map['en-US']).trim();
}

export function filterBasePresetsByOptions(
  base: readonly BotPreset[],
  options: BotOptions | undefined,
): BotPreset[] {
  if (!options) return [];
  const available = new Set(options.profiles.map((p) => p.name));
  return base.filter((p) => available.has(p.profile));
}

export function toDaltonChipPresets(
  declared: readonly DeclaredBotPreset[] | undefined,
  language: string,
): DaltonChipPreset[] {
  if (!declared || declared.length === 0) return [];
  return declared.map((p) => {
    const name = pickPresetText(p.name, language);
    return {
      id: `${DALTON_PRESET_PREFIX}${p.id}`,
      label: name,
      starter: pickPresetText(p.description, language),
      profile: '',
      tone: null,
      dalton: {
        name,
        handle: p.handle,
        ...(p.work_style ? { workStyle: p.work_style } : {}),
        ...(p.reply_style ? { replyStyle: p.reply_style } : {}),
      },
    };
  });
}

export function daltonPresetStylePatch(
  meta: DaltonPresetMeta | undefined,
  defaults: { workStyle: BotWorkStyle; replyStyle: BotReplyStyle },
): { workStyle: BotWorkStyle; replyStyle: BotReplyStyle } {
  return {
    workStyle: meta?.workStyle ?? defaults.workStyle,
    replyStyle: meta?.replyStyle ?? defaults.replyStyle,
  };
}

/**
 * React hook keeping all Dalton bot-preset adaptation outside upstream
 * `CreateBotDialog.tsx` and `createBot/presets.ts`.
 */
export function useDaltonBotPresets() {
  const { i18n } = useTranslation();
  const { botPresets: declared } = useCapabilities();

  const { extra, metaById } = useMemo(() => {
    const chips = toDaltonChipPresets(declared, i18n.language);
    const map = new Map<string, DaltonPresetMeta>();
    for (const chip of chips) map.set(chip.id, chip.dalton);
    return { extra: chips, metaById: map };
  }, [declared, i18n.language]);

  return useMemo(() => ({
    apply(upstream: readonly BotPreset[], options: BotOptions | undefined): BotPreset[] {
      const visible = filterBasePresetsByOptions(upstream, options);
      return [...visible, ...extra];
    },

    stylePatch(
      preset: { id: string } | null | undefined,
      defaults: { workStyle: BotWorkStyle; replyStyle: BotReplyStyle },
    ) {
      const meta = preset ? metaById.get(preset.id) : undefined;
      return daltonPresetStylePatch(meta, defaults);
    },

    applySuggestion(
      preset: { id: string } | null | undefined,
      answer: { workspaceId: string | null; picks: readonly BotNameSuggestion[] },
      changeSetup: (patch: { handsTo: string | null }) => void,
      fillName: (suggestion: BotNameSuggestion | undefined) => void,
    ) {
      const meta = preset ? metaById.get(preset.id) : undefined;
      if (meta) {
        changeSetup({ handsTo: null });
        fillName({ name: meta.name, handle: meta.handle });
      } else {
        changeSetup({ handsTo: answer.workspaceId });
        fillName(answer.picks[0]);
      }
    },
  }), [extra, metaById]);
}
