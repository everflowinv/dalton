// DALTON-HOOK(lazy-display-options): defer popover shell and choices off first paint
import { lazy, Suspense, useState } from 'react';
import { StaleBuildBoundary } from '@/components/StaleBuildBoundary';
import { DisplayOptionsButton } from './DisplayOptionsTrigger';

const LazyNavDisplayOptionsPopover = lazy(() =>
  import('./DisplayOptionsPopover').then((m) => ({ default: m.NavDisplayOptionsPopover })),
);

export default function NavDisplayOptions() {
  const [mounted, setMounted] = useState(false);
  const [open, setOpen] = useState(false);

  if (!mounted) {
    return (
      <DisplayOptionsButton
        aria-haspopup="dialog"
        aria-expanded={false}
        onClick={() => {
          setMounted(true);
          setOpen(true);
        }}
      />
    );
  }

  return (
    // DALTON-HOOK(lazy-display-options): mount popover chunk on first click
    <StaleBuildBoundary variant="toast">
      <Suspense fallback={<DisplayOptionsButton />}>
        <LazyNavDisplayOptionsPopover open={open} onOpenChange={setOpen} />
      </Suspense>
    </StaleBuildBoundary>
  );
}
