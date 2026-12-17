import { useSyncExternalStore } from 'react';
import { useFeatureEnabled } from '@/hooks/useFeatures';
import { useIsMobile } from '@/hooks/useIsMobile';
import { PAGE_TABS_FEATURE } from '@/components/PageTabs/pageTabsContext';
import {
  setRestorePageTabs,
  shouldRestorePageTabs,
  subscribeRestorePageTabs,
} from '@/lib/dalton/pageTabRestore';
import { ToggleRow } from '../../components/SettingsLayout';
import { useSettingCopy } from '../../components/useSettingCopy';
import { SETTINGS } from '../../sections';

/**
 * Per-user browser switch for restoring previous page tabs when reopening the app.
 * Shown under General > Display whenever page tabs are active (desktop only,
 * matching PageTabsProvider).
 */
export function DaltonRestorePageTabsToggle() {
  const copy = useSettingCopy();
  const isMobile = useIsMobile();
  const enabled = useFeatureEnabled(PAGE_TABS_FEATURE) && !isMobile;
  const restore = useSyncExternalStore(
    subscribeRestorePageTabs,
    () => shouldRestorePageTabs(),
  );

  if (!enabled) return null;

  return (
    <ToggleRow
      {...copy(SETTINGS.restorePageTabs)}
      checked={restore}
      onChange={() => {
        setRestorePageTabs(!restore);
      }}
    />
  );
}
