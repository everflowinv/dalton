import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  SettingRow,
  SettingsCardBody,
  SettingsGroup,
  ToggleRow,
} from '@/pages/Settings/components/SettingsLayout';
import { useSettingCopy } from '@/pages/Settings/components/useSettingCopy';
import { useSaveFailureToast } from '@/pages/Settings/panels/usePreferenceWrite';
import { SETTINGS } from '@/pages/Settings/sections';
import {
  detectWebPushState,
  disableWebPush,
  enableWebPush,
  getExistingWebPushSubscription,
  type WebPushViewState,
} from './webPush';

/**
 * Per-device Web Push notification toggle shown in Settings > General.
 * Lazy-loaded from `GeneralPanel.tsx` only on Dalton builds.
 */
export default function WebPushToggle() {
  const { t } = useTranslation();
  const copy = useSettingCopy();
  const reportFailure = useSaveFailureToast();
  const [viewState, setViewState] = useState<WebPushViewState>(() =>
    typeof window === 'undefined' ? 'hidden' : detectWebPushState({ subscribed: false }),
  );
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    const initial = detectWebPushState({ subscribed: false });
    if (initial === 'hidden' || initial === 'ios-install-guide' || initial === 'denied') {
      setViewState(initial);
      return () => {
        active = false;
      };
    }
    void getExistingWebPushSubscription()
      .then((sub) => {
        if (!active) return;
        setViewState(detectWebPushState({ subscribed: Boolean(sub) }));
      })
      .catch(() => {
        if (!active) return;
        setViewState('disabled');
      });
    return () => {
      active = false;
    };
  }, []);

  if (viewState === 'hidden') return null;

  const webPushCopy = copy(SETTINGS.webPush);

  if (viewState === 'ios-install-guide') {
    return (
      <SettingsGroup title={t('settings:dalton.webPush.group')}>
        <SettingsCardBody id={webPushCopy.id}>
          <span className="settings-row-label">{t('settings:dalton.webPush.iosTitle')}</span>
          <p className="settings-row-desc">{t('settings:dalton.webPush.iosIntro')}</p>
          <ol className="settings-row-desc mt-2 list-decimal space-y-1 pl-4">
            <li>{t('settings:dalton.webPush.iosStep1')}</li>
            <li>{t('settings:dalton.webPush.iosStep2')}</li>
            <li>{t('settings:dalton.webPush.iosStep3')}</li>
          </ol>
        </SettingsCardBody>
      </SettingsGroup>
    );
  }

  if (viewState === 'denied') {
    return (
      <SettingsGroup title={t('settings:dalton.webPush.group')}>
        <SettingRow
          id={webPushCopy.id}
          label={t('settings:dalton.webPush.deniedTitle')}
          description={t('settings:dalton.webPush.deniedDesc')}
        />
      </SettingsGroup>
    );
  }

  const checked = viewState === 'enabled';

  const handleToggle = () => {
    if (busy) return;
    setBusy(true);
    const save = (checked ? disableWebPush() : enableWebPush())
      .then((next) => {
        setViewState(next);
      })
      .finally(() => {
        setBusy(false);
      });
    void reportFailure(save);
  };

  return (
    <SettingsGroup title={t('settings:dalton.webPush.group')}>
      <ToggleRow
        {...webPushCopy}
        checked={checked}
        onChange={handleToggle}
      />
    </SettingsGroup>
  );
}
