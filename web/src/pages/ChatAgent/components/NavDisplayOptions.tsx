// DALTON-HOOK(lazy-display-options): defer popover shell and choices off first paint
import { lazy, Suspense, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { StaleBuildBoundary } from '@/components/StaleBuildBoundary';
import { DisplayOptionsButton } from './DisplayOptionsTrigger';

import { withCopy } from '@/i18n'; // DALTON-HOOK(i18n)
const LazyNavDisplayOptionsPopover = lazy(withCopy(() =>
  import('./DisplayOptionsPopover').then((m) => ({ default: m.NavDisplayOptionsPopover })),
  ['workspaces'],
));
// DALTON-HOOK(lazy-display-options): lazy-load BotDisplayOptions popover body off first paint
const LazyBotDisplayOptionsPopover = lazy(withCopy(() =>
  import('./DisplayOptionsPopover').then((m) => ({ default: m.BotDisplayOptionsPopover })),
  ['workspaces'],
));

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

/** Display options for the threads the bots handed work to: where they are
 *  listed and, under their bots, in what order and whether they start open. */
// DALTON-HOOK(lazy-display-options): defer bot display options popover chunk until first click
export function BotDisplayOptions() {
  const { t } = useTranslation();
  const [mounted, setMounted] = useState(false);
  const [open, setOpen] = useState(false);
  const label = t('nav.bots.displayOptions');

  if (!mounted) {
    return (
      <DisplayOptionsButton
        ariaLabel={label}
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
    <StaleBuildBoundary variant="toast">
      <Suspense fallback={<DisplayOptionsButton ariaLabel={label} />}>
        <LazyBotDisplayOptionsPopover open={open} onOpenChange={setOpen} />
      </Suspense>
    </StaleBuildBoundary>
  );
}
