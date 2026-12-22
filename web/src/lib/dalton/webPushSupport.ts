import { isDaltonBuild } from '@/config/brand';
import { isDesktopShell } from '@/lib/desktop';
import { isStandaloneDisplayMode } from './iosStandaloneShare';

/** The desktop app has notifications of its own. */
export const pushesHere = () => isDaltonBuild && !isDesktopShell();

function servedHere(win: Window): boolean {
  return pushesHere() && win.location.protocol === 'https:';
}

/** Safari on an iPhone, which only pushes to a site added to the Home Screen. */
export function isIosInstallOffered(win: Window = window): boolean {
  const ua = navigator.userAgent || '';
  const isSafari = /Safari/i.test(ua) && !/(CriOS|FxiOS|EdgiOS|OPiOS)/i.test(ua);
  return servedHere(win) && /iPhone/i.test(ua) && isSafari && !isStandaloneDisplayMode();
}

export function isWebPushOffered(win: Window = window): boolean {
  return servedHere(win) && 'serviceWorker' in navigator && 'PushManager' in win && 'Notification' in win;
}
