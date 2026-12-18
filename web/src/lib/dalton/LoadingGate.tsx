import React from 'react';
import type { SessionLoadingStore } from './sessionLoadingStore';

function SubscribedLoading({
  store,
  children,
}: {
  store: SessionLoadingStore;
  children: (isLoading: boolean) => React.ReactNode;
}): React.ReactNode {
  const [loading, setLoading] = React.useState(() => store.get());
  React.useEffect(() => {
    const sync = () => setLoading(store.get());
    sync();
    return store.subscribe(sync);
  }, [store]);
  return children(loading);
}

/**
 * Renders `children(loading)` using `fallback` directly when `store` is null
 * (active tail / standalone bubble), or subscribes a tiny leaf component to
 * `store` when mounted inside a settled prefix chunk.
 */
export function LoadingGate({
  store,
  fallback,
  children,
}: {
  store: SessionLoadingStore | null;
  fallback: boolean;
  children: (isLoading: boolean) => React.ReactNode;
}): React.ReactNode {
  if (!store) return children(fallback);
  return <SubscribedLoading store={store}>{children}</SubscribedLoading>;
}
