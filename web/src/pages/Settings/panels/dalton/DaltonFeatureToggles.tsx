import { useTranslation } from 'react-i18next';
import { useFeatures, useSetFeatureOverride } from '@/hooks/useFeatures';
import { SettingsGroup, ToggleRow } from '../../components/SettingsLayout';
import { useSettingCopy } from '../../components/useSettingCopy';
import { SETTINGS } from '../../sections';
import { useSaveFailureToast } from '../usePreferenceWrite';
import { settableFeature, type GeneralFeature } from './featureToggles';

const TOGGLES: readonly { feature: GeneralFeature; groupKey: string }[] = [
  { feature: 'prompt_suggestions', groupKey: 'settings:features.groups.chat.title' },
  { feature: 'wakeups', groupKey: 'settings:dalton.wakeupsGroup' },
  { feature: 'scratchpad', groupKey: 'settings:features.groups.long_threads.title' },
];

/** Feature opt-ins and opt-outs, through the same per-user override the
 *  Experiments page writes. Each shows only while the person may set it. */
export function DaltonFeatureToggles() {
  const { t } = useTranslation();
  const copy = useSettingCopy();
  const reportFailure = useSaveFailureToast();
  const { data: features } = useFeatures();
  const setFeatureOverride = useSetFeatureOverride();

  return TOGGLES.map(({ feature, groupKey }) => {
    const state = settableFeature(features, feature);
    if (state == null) return null;
    return (
      <SettingsGroup key={feature} title={t(groupKey)}>
        <ToggleRow
          {...copy(SETTINGS[feature])}
          checked={state.enabled}
          onChange={() => {
            void reportFailure(setFeatureOverride.mutateAsync({ key: feature, enabled: !state.enabled }));
          }}
        />
      </SettingsGroup>
    );
  });
}
