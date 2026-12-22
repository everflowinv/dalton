import { authSessionCheck } from '@/lib/authResets';
import { getAuthHeaders } from '@/lib/authToken';
import { userLocalStorage } from '@/lib/userStorage';
import { isIosInstallOffered, isWebPushOffered } from './webPushSupport';

export const WEB_PUSH_SW_URL = '/sw.js';
export const WEB_PUSH_ENABLED_KEY = 'dalton_web_push_enabled';

const API_BASE = ((import.meta.env.VITE_API_BASE_URL as string | undefined) ?? '').replace(/\/$/, '');
const VAPID_KEY_PATH = `${API_BASE}/api/v1/dalton/web-push/vapid-public-key`;
const SUBSCRIPTIONS_PATH = `${API_BASE}/api/v1/dalton/web-push/subscriptions`;

export type WebPushViewState = 'hidden' | 'ios-install-guide' | 'denied' | 'enabled' | 'disabled';

interface MinimalPushSubscription {
  endpoint: string;
  toJSON(): PushSubscriptionJSON;
  unsubscribe(): Promise<boolean>;
}

let swMessageListenerBound = false;

export function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = atob(base64);
  const buffer = new ArrayBuffer(raw.length);
  const output = new Uint8Array(buffer);
  for (let i = 0; i < raw.length; i += 1) {
    output[i] = raw.charCodeAt(i);
  }
  return output;
}

export function isWebPushOptedIn(): boolean {
  return userLocalStorage.getItem(WEB_PUSH_ENABLED_KEY) === '1';
}

export function detectWebPushState(options: { subscribed: boolean; win?: Window }): WebPushViewState {
  if (isIosInstallOffered(options.win)) return 'ios-install-guide';
  if (!isWebPushOffered(options.win)) return 'hidden';
  if (window.Notification.permission === 'denied') return 'denied';
  return options.subscribed && isWebPushOptedIn() ? 'enabled' : 'disabled';
}

export async function fetchVapidPublicKey(signal?: AbortSignal): Promise<string> {
  const headers = await getAuthHeaders();
  const res = await fetch(VAPID_KEY_PATH, {
    method: 'GET',
    headers: { Accept: 'application/json', ...headers },
    credentials: 'include',
    signal,
  });
  if (!res.ok) {
    throw new Error(`Failed to fetch VAPID public key (${res.status})`);
  }
  const data = (await res.json()) as { public_key?: string };
  if (!data?.public_key) {
    throw new Error('Missing VAPID public key');
  }
  return data.public_key;
}

export async function submitWebPushSubscription(
  subJson: PushSubscriptionJSON,
  signal?: AbortSignal,
): Promise<void> {
  const endpoint = subJson.endpoint?.trim();
  const p256dh = subJson.keys?.p256dh?.trim();
  const auth = subJson.keys?.auth?.trim();
  if (!endpoint || !p256dh || !auth) {
    throw new Error('Invalid push subscription payload');
  }
  const headers = await getAuthHeaders();
  const res = await fetch(SUBSCRIPTIONS_PATH, {
    method: 'POST',
    headers: {
      Accept: 'application/json',
      'Content-Type': 'application/json',
      ...headers,
    },
    credentials: 'include',
    body: JSON.stringify({ endpoint, keys: { p256dh, auth } }),
    signal,
  });
  if (!res.ok) {
    throw new Error(`Failed to save push subscription (${res.status})`);
  }
}

export async function deleteWebPushSubscription(
  endpoint: string,
  signal?: AbortSignal,
): Promise<void> {
  const trimmed = endpoint.trim();
  if (!trimmed) return;
  const headers = await getAuthHeaders();
  const res = await fetch(SUBSCRIPTIONS_PATH, {
    method: 'DELETE',
    headers: {
      'Content-Type': 'application/json',
      ...headers,
    },
    credentials: 'include',
    body: JSON.stringify({ endpoint: trimmed }),
    signal,
  });
  if (!res.ok && res.status !== 404) {
    throw new Error(`Failed to delete push subscription (${res.status})`);
  }
}

export async function getExistingWebPushSubscription(): Promise<MinimalPushSubscription | null> {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) {
    return null;
  }
  const registration = await navigator.serviceWorker.getRegistration(WEB_PUSH_SW_URL);
  if (!registration?.pushManager) return null;
  return (await registration.pushManager.getSubscription()) as MinimalPushSubscription | null;
}

// One browser subscription is shared by every account on the device, so taking
// it back and handing it to the next account run one after the other.
let revoked: Promise<void> = Promise.resolve();

/** Take back this browser's subscription, whichever account it was made for. */
export function revokeBrowserWebPush(): Promise<void> {
  revoked = revoked.then(async () => {
    try {
      await (await getExistingWebPushSubscription())?.unsubscribe();
    } catch {
      // Best-effort; the server prunes a dead endpoint on its 410.
    }
  });
  return revoked;
}

function bindServiceWorkerMessages(): void {
  if (swMessageListenerBound) return;
  swMessageListenerBound = true;
  navigator.serviceWorker.addEventListener('message', (event: MessageEvent) => {
    const data = event.data as { type?: string; path?: string } | null;
    if (data?.type === 'dalton-web-push-match-path') {
      event.ports?.[0]?.postMessage({ match: window.location.pathname === data.path });
    } else if (data?.type === 'dalton-web-push-subscription-changed') {
      void resyncWebPush();
    }
  });
}

async function getOrCreatePushSubscription(
  isSameSession: () => boolean,
): Promise<MinimalPushSubscription | null> {
  await revoked;
  const existingReg = await navigator.serviceWorker.getRegistration(WEB_PUSH_SW_URL);
  if (!existingReg) {
    await navigator.serviceWorker.register(WEB_PUSH_SW_URL, { scope: '/' });
  }
  const registration = await navigator.serviceWorker.ready;
  let sub = (await registration.pushManager.getSubscription()) as MinimalPushSubscription | null;
  if (!sub) {
    const publicKey = await fetchVapidPublicKey();
    if (!isSameSession()) return null;
    sub = (await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(publicKey),
    })) as MinimalPushSubscription;
  }
  if (!isSameSession()) {
    await sub.unsubscribe().catch(() => {});
    return null;
  }
  return sub;
}

export async function enableWebPush(): Promise<WebPushViewState> {
  const isSameSession = authSessionCheck();
  bindServiceWorkerMessages();
  // Asked first: Safari only shows the prompt while the tap is still active.
  const permission = await window.Notification.requestPermission();
  if (!isSameSession()) return 'disabled';
  if (permission === 'denied') {
    return 'denied';
  }
  if (permission !== 'granted') {
    return 'disabled';
  }
  const sub = await getOrCreatePushSubscription(isSameSession);
  if (!sub) return 'disabled';
  await submitWebPushSubscription(sub.toJSON());
  if (!isSameSession()) {
    await sub.unsubscribe().catch(() => {});
    return 'disabled';
  }
  userLocalStorage.setItem(WEB_PUSH_ENABLED_KEY, '1');
  return 'enabled';
}

export async function disableWebPush(): Promise<WebPushViewState> {
  const isSameSession = authSessionCheck();
  const existing = await getExistingWebPushSubscription();
  if (existing) {
    await deleteWebPushSubscription(existing.endpoint);
    // Signed out meanwhile: that already took this subscription back.
    if (!isSameSession()) return 'disabled';
    await existing.unsubscribe();
  }
  if (isSameSession()) userLocalStorage.removeItem(WEB_PUSH_ENABLED_KEY);
  return 'disabled';
}

/** Drop the subscription on the server and in the browser; neither waits for the other. */
export async function dropWebPushOnLogout(signal: AbortSignal): Promise<void> {
  const existing = await getExistingWebPushSubscription();
  // Past the wait, sign-out has gone on and taken the subscription back itself.
  if (!existing || signal.aborted) return;
  await Promise.allSettled([
    revokeBrowserWebPush(),
    deleteWebPushSubscription(existing.endpoint, signal),
  ]);
}

/**
 * Bring this browser's subscription in line with the signed-in account: bound
 * to it if it turned push on here, taken back if another account left it.
 */
export async function resyncWebPush(): Promise<void> {
  if (!isWebPushOffered()) return;

  bindServiceWorkerMessages();

  if (!isWebPushOptedIn()) {
    await revokeBrowserWebPush();
    return;
  }
  if (window.Notification.permission !== 'granted') return;

  const isSameSession = authSessionCheck();
  try {
    const sub = await getOrCreatePushSubscription(isSameSession);
    if (!sub) return;
    await submitWebPushSubscription(sub.toJSON());
    if (!isSameSession()) {
      await sub.unsubscribe().catch(() => {});
    }
  } catch {
    // Best-effort; user can re-toggle in Settings.
  }
}
