import { getUserLocalItem, userLocalStorage, userSessionStorage } from '@/lib/userStorage';

/** Per-user browser preference controlling whether page tabs restore on reopen. Defaults to true. */
export const RESTORE_PAGE_TABS_KEY = 'dalton-restore-page-tabs';

/** Session key storing the single freshly minted tab id while this browser tab stays in fresh-start mode. */
export const FRESH_START_SESSION_KEY = 'dalton-page-tabs-fresh-start';

let bypassReopenSkip = false;

/**
 * Runs `fn` with reopen-skip temporarily bypassed (used for in-place account
 * switches where the incoming account has no session history in this tab yet).
 */
export function withReopenRestoreAllowed<T>(fn: () => T): T {
  const prev = bypassReopenSkip;
  bypassReopenSkip = true;
  try {
    return fn();
  } finally {
    bypassReopenSkip = prev;
  }
}

/**
 * Whether saved page tabs should be restored on reopen for `user` (or the
 * current storage user when omitted). Defaults to `true` when unset or invalid.
 */
export function shouldRestorePageTabs(user?: string | null): boolean {
  const raw = user === undefined
    ? userLocalStorage.getItem(RESTORE_PAGE_TABS_KEY)
    : user
      ? getUserLocalItem(user, RESTORE_PAGE_TABS_KEY)
      : null;
  return raw !== 'false';
}

/**
 * True when `user` disabled reopen restore AND this browser tab is either
 * already in fresh-start mode or reopening with none of `sessionKeys` in
 * `userSessionStorage`.
 */
export function shouldSkipRestoringPageTabs(
  user: string | null,
  sessionKeys: readonly string[],
): boolean {
  if (bypassReopenSkip || !user) return false;
  // A fresh-start session stays fresh until the user opens or closes a tab, even if the preference is re-enabled meanwhile.
  if (userSessionStorage.getItem(FRESH_START_SESSION_KEY) !== null) return true;
  if (shouldRestorePageTabs(user)) return false;
  return !sessionKeys.some((key) => userSessionStorage.getItem(key) !== null);
}

/**
 * Records the freshly minted single tab id in `userSessionStorage` when a fresh
 * reopen (or a reload while still in fresh-start mode) skipped restoring saved tabs.
 */
export function markFreshReopenTabIfSkipped(
  user: string | null,
  id: string,
  sessionKeys: readonly string[],
): void {
  if (!user || !shouldSkipRestoringPageTabs(user, sessionKeys)) return;
  userSessionStorage.setItem(FRESH_START_SESSION_KEY, id);
}

/**
 * True while this browser tab is in fresh-start mode and `record` still holds
 * only that single tab id (regardless of path changes). Removes the session key
 * once the user opens or closes/replaces tabs so normal saving resumes.
 */
export function shouldSkipInitialReopenSave(record: string): boolean {
  const freshId = userSessionStorage.getItem(FRESH_START_SESSION_KEY);
  if (freshId === null) return false;
  try {
    const parsed = JSON.parse(record) as {
      tabs?: Array<{ id?: unknown }>;
    };
    if (
      Array.isArray(parsed?.tabs) &&
      parsed.tabs.length === 1 &&
      parsed.tabs[0]?.id === freshId
    ) {
      return true;
    }
  } catch {
    // Fall through and let normal save handle malformed input.
  }
  userSessionStorage.removeItem(FRESH_START_SESSION_KEY);
  return false;
}
