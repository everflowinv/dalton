import { isDaltonBuild } from '@/config/brand';
import { registerAuthReset } from '@/lib/authResets';
import { isDesktopShell } from '@/lib/desktop';

/**
 * The account moves that change who this browser's push subscription speaks
 * for. Loaded with the sign-in code, so a session that is already over when the
 * page opens still drops the subscription the last account left; the push code
 * itself stays in its own chunk.
 */
const WEB_PUSH_LOGOUT_TIMEOUT_MS = 2000;

const load = () => import('./webPush');
// The desktop app has notifications of its own.
const pushesHere = () => isDaltonBuild && !isDesktopShell();

// Session expiry, password change, cross-tab sign-out, /auth/sync 403.
registerAuthReset(() => {
  if (pushesHere()) void load().then((m) => m.revokeBrowserWebPush()).catch(() => {});
});

export function webPushSignedIn(): void {
  if (pushesHere()) void load().then((m) => m.resyncWebPush()).catch(() => {});
}

/** Called while still signed in; sign-out waits for it two seconds at most. */
export async function webPushSigningOut(): Promise<void> {
  if (!pushesHere()) return;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), WEB_PUSH_LOGOUT_TIMEOUT_MS);
  const timedOut = new Promise<void>((resolve) => {
    ctrl.signal.addEventListener('abort', () => resolve(), { once: true });
  });
  const dropped = load().then((m) => m.dropWebPushOnLogout(ctrl.signal)).catch(() => {});
  await Promise.race([dropped, timedOut]);
  clearTimeout(timer);
}
