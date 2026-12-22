// @vitest-environment-options {"url": "https://app.example.com/"}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const state = vi.hoisted(() => ({
  isDaltonBuild: true,
  desktopShell: false,
  authHeaders: { Authorization: 'Bearer tok-1' } as Record<string, string>,
  reportFailure: vi.fn((p: Promise<unknown>) => p.then(() => undefined, () => undefined)),
}));

vi.mock('@/config/brand', () => ({
  get isDaltonBuild() {
    return state.isDaltonBuild;
  },
  isCoreProfileBuild: false,
}));

vi.mock('@/config/daltonAuth', () => ({
  isDaltonAuth: true,
}));

vi.mock('@/lib/desktop', () => ({
  isDesktopShell: () => state.desktopShell,
}));

vi.mock('@/lib/authToken', () => ({
  getAuthHeaders: () => Promise.resolve(state.authHeaders),
}));

vi.mock('@/pages/Settings/components/useSettingCopy', () => ({
  useSettingCopy: () => (entry: { anchor: string; labelKey: string; descKey: string }) => ({
    id: entry.anchor,
    label: entry.labelKey,
    description: entry.descKey,
  }),
}));

vi.mock('@/pages/Settings/panels/usePreferenceWrite', () => ({
  useSaveFailureToast: () => state.reportFailure,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

import { runAuthResets } from '@/lib/authResets';
import { setStorageUser, userLocalStorage } from '@/lib/userStorage';
import {
  WEB_PUSH_ENABLED_KEY,
  detectWebPushState,
  disableWebPush,
  enableWebPush,
  resyncWebPush,
} from '../webPush';
import { webPushSigningOut } from '../webPushSession';
import WebPushToggle from '../WebPushToggle';
import { shouldPublishWebPushSw } from '../webPushSwPlugin';

function makeFakeSubscription(endpoint = 'https://web.push.apple.com/sub-1') {
  return {
    endpoint,
    toJSON: () => ({
      endpoint,
      keys: { p256dh: 'B' + 'A'.repeat(86), auth: 'A'.repeat(22) },
    }),
    unsubscribe: vi.fn().mockResolvedValue(true),
  };
}

function setupBrowserEnv(overrides?: {
  userAgent?: string;
  standalone?: boolean;
  permission?: NotificationPermission;
  hasPush?: boolean;
  existingSub?: ReturnType<typeof makeFakeSubscription> | null;
  registered?: boolean;
}) {
  const existingSub = overrides?.existingSub ?? null;
  const createdSub = makeFakeSubscription();
  const pushManager = {
    getSubscription: vi.fn().mockResolvedValue(existingSub),
    subscribe: vi.fn().mockResolvedValue(createdSub),
  };
  const registration = { pushManager };
  const serviceWorker = {
    getRegistration: vi.fn().mockResolvedValue(overrides?.registered === false ? undefined : registration),
    register: vi.fn().mockResolvedValue(registration),
    ready: Promise.resolve(registration),
    addEventListener: vi.fn(),
  };
  const NotificationCtor = {
    permission: overrides?.permission ?? 'default',
    requestPermission: vi.fn().mockResolvedValue('granted'),
  };

  Object.defineProperty(navigator, 'userAgent', {
    configurable: true,
    value: overrides?.userAgent ?? 'Mozilla/5.0 (Macintosh; Intel Mac OS X) AppleWebKit/537.36 Chrome/130.0',
  });
  Object.defineProperty(navigator, 'standalone', {
    configurable: true,
    value: overrides?.standalone ?? false,
  });
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: overrides?.standalone ?? false }),
  });

  if (overrides?.hasPush === false) {
    Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: undefined });
    delete (navigator as unknown as Record<string, unknown>).serviceWorker;
    delete (window as unknown as Record<string, unknown>).PushManager;
    delete (window as unknown as Record<string, unknown>).Notification;
  } else {
    Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: serviceWorker });
    Object.defineProperty(window, 'PushManager', { configurable: true, value: function PushManager() {} });
    Object.defineProperty(window, 'Notification', { configurable: true, value: NotificationCtor });
  }

  return { serviceWorker, pushManager, registration, NotificationCtor, createdSub };
}

describe('webPush', () => {
  beforeEach(() => {
    state.isDaltonBuild = true;
    state.desktopShell = false;
    state.authHeaders = { Authorization: 'Bearer tok-1' };
    state.reportFailure.mockClear();
    window.localStorage.clear();
    setStorageUser('u-1');
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    setStorageUser(null);
  });

  it('hides toggle in desktop shell, non-HTTPS, unsupported browser, and non-Dalton builds', () => {
    setupBrowserEnv();
    state.desktopShell = true;
    expect(detectWebPushState({ subscribed: false })).toBe('hidden');
    state.desktopShell = false;
    state.isDaltonBuild = false;
    expect(detectWebPushState({ subscribed: false })).toBe('hidden');
    state.isDaltonBuild = true;
    expect(
      detectWebPushState({
        subscribed: false,
        win: {
          location: { protocol: 'http:' },
          matchMedia: window.matchMedia,
          Notification: (window as unknown as Record<string, unknown>).Notification,
          PushManager: (window as unknown as Record<string, unknown>).PushManager,
        } as unknown as Window,
      }),
    ).toBe('hidden');

    setupBrowserEnv({ hasPush: false });
    expect(detectWebPushState({ subscribed: false })).toBe('hidden');
  });

  it('requires both browser subscription and per-user opt-in flag to show enabled', () => {
    setupBrowserEnv({ permission: 'granted' });
    expect(detectWebPushState({ subscribed: true })).toBe('disabled');
    userLocalStorage.setItem(WEB_PUSH_ENABLED_KEY, '1');
    expect(detectWebPushState({ subscribed: false })).toBe('disabled');
    expect(detectWebPushState({ subscribed: true })).toBe('enabled');
  });

  it('shows 3-step guide in iPhone Safari when not added to Home Screen', () => {
    setupBrowserEnv({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1',
      standalone: false,
      hasPush: false,
    });
    render(<WebPushToggle />);
    expect(screen.getByText('settings:dalton.webPush.iosStep1')).toBeInTheDocument();
    expect(screen.getByText('settings:dalton.webPush.iosStep2')).toBeInTheDocument();
    expect(screen.getByText('settings:dalton.webPush.iosStep3')).toBeInTheDocument();
  });

  it('requests permission first, registers sw.js, awaits ready, and saves per-user flag', async () => {
    const user = userEvent.setup();
    const order: string[] = [];
    const env = setupBrowserEnv({ permission: 'default', existingSub: null, registered: false });
    env.NotificationCtor.requestPermission.mockImplementation(async () => {
      order.push('permission');
      return 'granted';
    });
    env.serviceWorker.register.mockImplementation(async () => {
      order.push('register');
      return env.registration;
    });
    env.pushManager.subscribe.mockImplementation(async () => {
      order.push('subscribe');
      return env.createdSub;
    });

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith('/vapid-public-key')) {
        return new Response(JSON.stringify({ public_key: 'B' + 'A'.repeat(86) }), { status: 200 });
      }
      return new Response(JSON.stringify({ id: 'sub-1' }), { status: 200 });
    });

    render(<WebPushToggle />);
    const toggle = await screen.findByRole('switch');
    expect(env.serviceWorker.register).not.toHaveBeenCalled();

    await user.click(toggle);
    await waitFor(() => expect(env.serviceWorker.register).toHaveBeenCalledWith('/sw.js', { scope: '/' }));
    expect(order).toEqual(['permission', 'register', 'subscribe']);
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/dalton/web-push/subscriptions'),
      expect.objectContaining({ method: 'POST' }),
    );
    expect(userLocalStorage.getItem(WEB_PUSH_ENABLED_KEY)).toBe('1');
    // Scoped per user: another account does not inherit this flag.
    setStorageUser('u-2');
    expect(userLocalStorage.getItem(WEB_PUSH_ENABLED_KEY)).toBeNull();
  });

  it('aborts stale enableWebPush submit and unsubscribes when session changes', async () => {
    const env = setupBrowserEnv({ permission: 'granted', existingSub: null, registered: true });
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith('/vapid-public-key')) {
        return new Response(JSON.stringify({ public_key: 'B' + 'A'.repeat(86) }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    });
    env.pushManager.subscribe.mockImplementation(async () => {
      runAuthResets();
      return env.createdSub;
    });

    const next = await enableWebPush();
    expect(next).toBe('disabled');
    expect(env.createdSub.unsubscribe).toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/dalton/web-push/subscriptions'),
      expect.anything(),
    );
  });

  it('unsubscribes both server and browser on logout, even when DELETE fails or times out', async () => {
    const sub = makeFakeSubscription('https://fcm.googleapis.com/fcm/send/abc');
    setupBrowserEnv({ permission: 'granted', existingSub: sub });

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('network down'));
    await webPushSigningOut();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/dalton/web-push/subscriptions'),
      expect.objectContaining({ method: 'DELETE' }),
    );
    expect(sub.unsubscribe).toHaveBeenCalledTimes(1);

    // Timeout cap still resolves cleanly.
    vi.useFakeTimers();
    fetchSpy.mockImplementation(() => new Promise(() => {}));
    const pending = webPushSigningOut();
    await vi.advanceTimersByTimeAsync(2000);
    await expect(pending).resolves.toBeUndefined();
    expect(sub.unsubscribe).toHaveBeenCalledTimes(2);
  });

  it('revokes browser subscription on auth reset (session expiry / cross-tab sign-out)', async () => {
    const sub = makeFakeSubscription('https://web.push.apple.com/reset');
    setupBrowserEnv({ permission: 'granted', existingSub: sub });

    runAuthResets();
    await waitFor(() => expect(sub.unsubscribe).toHaveBeenCalledTimes(1));
  });

  it('re-submits subscription on login only for the opted-in account', async () => {
    const sub = makeFakeSubscription('https://web.push.apple.com/re-sync');
    setupBrowserEnv({ permission: 'granted', existingSub: sub });
    setStorageUser('u-1');
    userLocalStorage.setItem(WEB_PUSH_ENABLED_KEY, '1');
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));

    await resyncWebPush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/dalton/web-push/subscriptions'),
      expect.objectContaining({
        method: 'POST',
        body: expect.stringContaining(sub.endpoint),
      }),
    );

    fetchSpy.mockClear();
    setStorageUser('u-2');
    await resyncWebPush();
    expect(fetchSpy).not.toHaveBeenCalled();
    // What the last account left on this device is taken back.
    expect(sub.unsubscribe).toHaveBeenCalledTimes(1);
  });

  it('takes back the browser subscription on logout while the token is still being read', async () => {
    const sub = makeFakeSubscription();
    setupBrowserEnv({ permission: 'granted', existingSub: sub });
    state.authHeaders = new Promise(() => {}) as unknown as Record<string, string>;
    vi.useFakeTimers();
    const pending = webPushSigningOut();
    await vi.advanceTimersByTimeAsync(2000);
    await pending;
    expect(sub.unsubscribe).toHaveBeenCalledTimes(1);
  });

  it('keeps the next account\'s setting when a slow turn-off lands after the switch', async () => {
    const sub = makeFakeSubscription();
    setupBrowserEnv({ permission: 'granted', existingSub: sub });
    userLocalStorage.setItem(WEB_PUSH_ENABLED_KEY, '1');
    vi.spyOn(globalThis, 'fetch').mockImplementation(async () => {
      runAuthResets();
      setStorageUser('u-2');
      userLocalStorage.setItem(WEB_PUSH_ENABLED_KEY, '1');
      return new Response('{}', { status: 200 });
    });
    await disableWebPush();
    expect(userLocalStorage.getItem(WEB_PUSH_ENABLED_KEY)).toBe('1');
  });

  it('matches brand.ts isDaltonBuild criteria in shouldPublishWebPushSw', () => {
    expect(shouldPublishWebPushSw({})).toBe(false);
    expect(shouldPublishWebPushSw({ VITE_BRAND_NAME: 'Acme' })).toBe(false);
    expect(shouldPublishWebPushSw({ VITE_DALTON_PROFILE: 'core' })).toBe(true);
    expect(shouldPublishWebPushSw({ VITE_BRAND_MARK: 'everflow' })).toBe(true);
    expect(shouldPublishWebPushSw({ VITE_DALTON_UI: 'true' })).toBe(true);
    expect(shouldPublishWebPushSw({ VITE_DALTON_UI: 'false', VITE_DALTON_PROFILE: 'core' })).toBe(false);
  });
});
