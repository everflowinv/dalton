import { isCoreProfileBuild } from '@/config/brand';
import { isDesktopShell } from '@/lib/desktop';

export const EVERFLOW_DOWNLOAD_PATH = '/download';

/** Where Dalton builds send someone for the apps: Everflow to its own page, Core
 *  to the `VITE_DOWNLOAD_URL` its install sets. Null inside the desktop app. */
export function getDaltonDesktopDownloadUrl(): string | null {
  if (isDesktopShell()) return null;
  if (!isCoreProfileBuild) return EVERFLOW_DOWNLOAD_PATH;
  return (import.meta.env.VITE_DOWNLOAD_URL as string | undefined)?.trim() || null;
}
