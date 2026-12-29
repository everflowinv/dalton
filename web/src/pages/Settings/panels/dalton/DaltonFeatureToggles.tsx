import { useTranslation } from 'react-i18next';
import { useFeatures, useSetFeatureOverride } from '@/hooks/useFeatures';
import { SettingsGroup, ToggleRow } from '../../components/SettingsLayout';
import { useSettingCopy } from '../../components/useSettingCopy';
import { SETTINGS } from '../../sections';
import { useSaveFailureToast } from '../usePreferenceWrite';
import { settableFeature, type GeneralFeature } from './featureToggles';

const GROUPS: readonly { titleKey: string; features: readonly GeneralFeature[] }[] = [
  { titleKey: 'settings:features.groups.chat.title', features: ['prompt_suggestions', 'file_mentions'] },
  { titleKey: 'settings:dalton.wakeupsGroup', features: ['wakeups'] },
  { titleKey: 'settings:features.groups.long_threads.title', features: ['scratchpad'] },
];

/** Feature opt-ins and opt-outs, through the same per-user override the
 *  Experiments page writes. Each shows only while the person may set it. */
export function DaltonFeatureToggles() {
  const { t } = useTranslation();
  const copy = useSettingCopy();
  const reportFailure = useSaveFailureToast();
  const { data: features } = useFeatures();
  const setFeatureOverride = useSetFeatureOverride();

  return GROUPS.map(({ titleKey, features: keys }) => {
    const rows = keys.flatMap((key) => settableFeature(features, key) ?? []);
    if (rows.length === 0) return null;
    return (
      <SettingsGroup key={titleKey} title={t(titleKey)}>
        {rows.map(({ key, enabled }) => (
          <ToggleRow
            key={key}
            {...copy(SETTINGS[key as GeneralFeature])}
            checked={enabled}
            onChange={() => {
              void reportFailure(setFeatureOverride.mutateAsync({ key, enabled: !enabled }));
            }}
          />
        ))}
      </SettingsGroup>
    );
  });
}
