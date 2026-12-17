import { createEmitter } from '@/lib/emitter';
import { subscribeStorageUser, userLocalStorage } from '@/lib/userStorage';
import { RESTORE_PAGE_TABS_KEY, shouldRestorePageTabs } from './pageTabRestoreRead';

export { RESTORE_PAGE_TABS_KEY, shouldRestorePageTabs };

const localWrites = createEmitter();

/** Saves the current user's preference for restoring page tabs on reopen. */
export function setRestorePageTabs(enabled: boolean): void {
  userLocalStorage.setItem(RESTORE_PAGE_TABS_KEY, enabled ? 'true' : 'false');
  localWrites.emit();
}

/** Subscribes to local, cross-tab, and account-switch changes for the restore preference. */
export function subscribeRestorePageTabs(listener: () => void): () => void {
  const unsubLocal = localWrites.subscribe(listener);
  const unsubUser = subscribeStorageUser(listener);
  const onStorage = (event: StorageEvent) => {
    if (
      event.key === null ||
      event.key === RESTORE_PAGE_TABS_KEY ||
      event.key.endsWith(`:${RESTORE_PAGE_TABS_KEY}`)
    ) {
      listener();
    }
  };
  if (typeof window !== 'undefined') window.addEventListener('storage', onStorage);
  return () => {
    unsubLocal();
    unsubUser();
    if (typeof window !== 'undefined') window.removeEventListener('storage', onStorage);
  };
}
