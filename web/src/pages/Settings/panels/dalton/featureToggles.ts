import type { FeatureState } from '@/types/api';
import type { DaltonSettingVisibilityContext } from './visibilityContext';

/** The feature switches General carries while Experiments stays hidden. */
export type GeneralFeature = 'wakeups' | 'scratchpad' | 'prompt_suggestions' | 'file_mentions';

/** The feature's flag when the person may switch it themselves: listed (on for
 *  the deployment), on a gate a person sets, and not set by the organization. */
export function settableFeature(
  features: readonly FeatureState[] | undefined,
  key: string,
): FeatureState | null {
  const feature = features?.find((f) => f.key === key);
  if (feature == null || feature.set_by_organization) return null;
  return feature.gate === 'opt_in' || feature.gate === 'opt_out' ? feature : null;
}

/** Settings search shows a feature's switch exactly when the switch is drawn. */
const showsFeatureToggle = (key: GeneralFeature) =>
  (ctx?: DaltonSettingVisibilityContext | null): boolean => settableFeature(ctx?.features, key) !== null;

/** Settings search entries for the switches. */
export const DALTON_FEATURE_TOGGLE_SETTINGS = {
  wakeups: {
    section: 'general',
    anchor: 'wakeups',
    labelKey: 'settings:dalton.wakeupsLabel',
    descKey: 'settings:dalton.wakeupsDesc',
    keywords: '唤醒 跟进 到价提醒 定时提醒 wakeups follow up price alert',
    visibleWhen: showsFeatureToggle('wakeups'),
  },
  scratchpad: {
    section: 'general',
    anchor: 'scratchpad',
    labelKey: 'settings:dalton.scratchpadLabel',
    descKey: 'settings:dalton.scratchpadDesc',
    keywords: '草稿本 草稿区 笔记 长对话 scratchpad notes long threads',
    visibleWhen: showsFeatureToggle('scratchpad'),
  },
  prompt_suggestions: {
    section: 'general',
    anchor: 'prompt-suggestions',
    labelKey: 'settings:dalton.promptSuggestionsLabel',
    descKey: 'settings:dalton.promptSuggestionsDesc',
    keywords: '下一条消息建议 预测下一句 输入框 suggested next message suggestion',
    visibleWhen: showsFeatureToggle('prompt_suggestions'),
  },
  file_mentions: {
    section: 'general',
    anchor: 'file-mentions',
    labelKey: 'settings:dalton.fileMentionsLabel',
    descKey: 'settings:dalton.fileMentionsDesc',
    keywords: '引用文件 提及文件 输入框 @ mention files',
    visibleWhen: showsFeatureToggle('file_mentions'),
  },
} as const;
