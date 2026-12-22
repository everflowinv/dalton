/**
 * Search index entry for the per-device Web Push toggle under
 * Settings -> General -> Notifications.
 */
import { isIosInstallOffered, isWebPushOffered } from './webPushSupport';

export const DALTON_WEB_PUSH_SETTINGS = {
  webPush: {
    section: 'general',
    anchor: 'dalton-web-push',
    labelKey: 'settings:dalton.webPush.label',
    descKey: 'settings:dalton.webPush.desc',
    keywords: '本机推送 网页推送 锁屏提醒 通知 iPhone 主屏幕 web push notification',
    visibleWhen: () => isWebPushOffered() || isIosInstallOffered(),
  },
} as const;
