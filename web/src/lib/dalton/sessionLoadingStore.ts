import React from 'react';

export interface SessionLoadingStore {
  /** Latest committed loading state observed by UI subscribers. */
  get: () => boolean;
  /** Live loading state updated in layout effect for imperative handlers (e.g. Enter-to-save). */
  getLive: () => boolean;
  subscribe: (listener: () => void) => () => void;
  setLive: (next: boolean) => void;
  notify: (next: boolean) => void;
}

export function createSessionLoadingStore(initial: boolean): SessionLoadingStore {
  let value = initial;
  let live = initial;
  const listeners = new Set<() => void>();
  return {
    get: () => value,
    getLive: () => live,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    setLive: (next) => {
      live = next;
    },
    notify: (next) => {
      live = next;
      if (value === next) return;
      value = next;
      for (const listener of [...listeners]) listener();
    },
  };
}

export const SessionLoadingContext = React.createContext<SessionLoadingStore | null>(null);

/**
 * Holds one identity-stable loading store per `MessageList` so `isLoading`
 * flips on Send / Turn End never pass through the memoized settled-prefix
 * slice or re-render settled `MessageBubble`s.
 *
 * `setLive` runs in `useLayoutEffect` so imperative guards never race;
 * `notify` runs in passive `useEffect` (after the Send click paints) so
 * updating history action rows never blocks Send click INP and executes once
 * in a single normal commit instead of starving as a deferred transition.
 */
export function useSessionLoadingStore(isLoading: boolean): SessionLoadingStore {
  const [store] = React.useState(() => createSessionLoadingStore(isLoading));
  React.useLayoutEffect(() => {
    store.setLive(isLoading);
  }, [store, isLoading]);
  React.useEffect(() => {
    store.notify(isLoading);
  }, [store, isLoading]);
  return store;
}

/** Reads the store reference without subscribing to value changes. */
export function useSessionLoadingStoreContext(): SessionLoadingStore | null {
  return React.useContext(SessionLoadingContext);
}
