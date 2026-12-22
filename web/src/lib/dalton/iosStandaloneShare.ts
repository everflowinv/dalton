import { authSessionCheck, registerAuthReset } from '@/lib/authResets';

/**
 * Helpers for standalone home-screen web apps (iOS "Add to Home Screen" / PWA).
 */
interface NavigatorWithStandalone extends Navigator {
  standalone?: boolean;
}

/** Whether the current document is running in standalone (home-screen) display mode. */
export function isStandaloneDisplayMode(): boolean {
  if (typeof window === 'undefined') return false;
  if ((navigator as NavigatorWithStandalone).standalone === true) return true;
  if (typeof window.matchMedia === 'function') {
    return window.matchMedia('(display-mode: standalone)').matches;
  }
  return false;
}

/** Whether the current device is running iOS / iPadOS. */
export function isIosDevice(): boolean {
  if (typeof navigator === 'undefined') return false;
  const ua = navigator.userAgent || '';
  if (/iPad|iPhone|iPod/.test(ua)) return true;
  return navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1;
}

/** Whether Web Share API is available for sharing links. */
export function isNativeShareSupported(): boolean {
  return typeof navigator !== 'undefined' && typeof navigator.share === 'function';
}

function errorName(err: unknown): string | undefined {
  if (!err || typeof err !== 'object' || !('name' in err)) return undefined;
  const name = (err as { name?: unknown }).name;
  return typeof name === 'string' ? name : undefined;
}

function isAbortError(err: unknown): boolean {
  return errorName(err) === 'AbortError';
}

function isNotAllowedError(err: unknown): boolean {
  return errorName(err) === 'NotAllowedError';
}

const openPrompts = new Set<() => void>();

// A prompt holds its file, so it goes with the account that downloaded it.
registerAuthReset(() => {
  for (const dismiss of openPrompts) dismiss();
  openPrompts.clear();
});

async function promptRetryShare(file: File, onFallback: () => void, sameSession: () => boolean): Promise<void> {
  // Loaded on use: `inertUrl` imports this module from node-only code paths.
  const [{ createElement }, { default: i18n }, { ToastAction }, { toast }] = await Promise.all([
    import('react'),
    import('@/i18n'),
    import('@/components/ui/toast'),
    import('@/components/ui/use-toast'),
  ]);
  if (!sameSession()) return;
  const actionLabel = i18n.t('dalton.saveFile.action');
  const handle = toast({
    description: i18n.t('dalton.saveFile.ready', { name: file.name }),
    pinned: true,
    action: createElement(
      ToastAction,
      {
        altText: actionLabel,
        className: 'h-9 md:h-7',
        onClick: () => {
          handle.dismiss();
          openPrompts.delete(handle.dismiss);
          if (!sameSession()) return;
          try {
            void navigator.share({ files: [file] }).catch((err: unknown) => {
              if (!isAbortError(err)) onFallback();
            });
          } catch (err: unknown) {
            if (!isAbortError(err)) onFallback();
          }
        },
      },
      actionLabel,
    ),
  });
  openPrompts.add(handle.dismiss);
}

/**
 * In iOS standalone web apps there is no browser download bar or save menu.
 * Hand the file to the system share sheet (`navigator.share({ files })`) when
 * supported; returns `null` synchronously if unavailable or outside iOS
 * standalone so the caller can fall back to `<a download>`.
 *
 * Calls `navigator.share` synchronously to preserve transient user activation.
 * - User cancellation (`AbortError`) resolves to `true` (no fallback).
 * - Expired gesture (`NotAllowedError`) shows a pinned toast with a "Save file"
 *   button that retries sharing the same `File` on a fresh tap, and resolves `true`.
 * - Any other failure resolves to `false` so the caller falls back to `onFallback`.
 */
export function tryShareDownloadedBlob(
  blob: Blob,
  name: string,
  onFallback?: () => void,
): Promise<boolean> | null {
  if (!isStandaloneDisplayMode() || !isIosDevice()) return null;
  if (
    typeof File === 'undefined'
    || typeof navigator.share !== 'function'
    || typeof navigator.canShare !== 'function'
  ) {
    return null;
  }
  const file = new File([blob], name, { type: blob.type || 'application/octet-stream' });
  try {
    if (!navigator.canShare({ files: [file] })) return null;
  } catch {
    return null;
  }
  const sameSession = authSessionCheck();
  const fallback = () => {
    if (sameSession()) onFallback?.();
  };
  const handleRejection = (err: unknown): boolean => {
    if (isAbortError(err) || !sameSession()) return true;
    if (isNotAllowedError(err)) {
      void promptRetryShare(file, fallback, sameSession).catch(fallback);
      return true;
    }
    return false;
  };
  try {
    return navigator.share({ files: [file] }).then(() => true, handleRejection);
  } catch (err: unknown) {
    return Promise.resolve(handleRejection(err));
  }
}

/** Whether the share sheet took over saving `blob`; `saveThroughLink` runs if it then fails. */
export function shareInsteadOfDownload(blob: Blob, name: string, saveThroughLink: () => void): boolean {
  const sameSession = authSessionCheck();
  const shared = tryShareDownloadedBlob(blob, name, saveThroughLink);
  if (!shared) return false;
  void shared.then((handled) => {
    if (!handled && sameSession()) saveThroughLink();
  });
  return true;
}

/** Share a URL through the OS native share sheet, ignoring user cancellation. */
export async function shareUrlNative(url: string, title?: string): Promise<boolean> {
  if (!isNativeShareSupported()) return false;
  try {
    await navigator.share(title ? { title, url } : { url });
    return true;
  } catch (err: unknown) {
    if (isAbortError(err)) return true;
    console.error('[shareUrlNative] Native share failed:', err);
    return false;
  }
}
