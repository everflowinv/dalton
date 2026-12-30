import { lazy, Suspense } from 'react';
import { isDaltonBuild } from '@/config/brand';
import { withCopy } from '@/i18n';

const OwnComputerNotice = lazy(withCopy(() => import('./OwnComputerNotice'), ['dalton']));

export function OwnComputerNoticeSlot() {
  return isDaltonBuild ? <Suspense fallback={null}><OwnComputerNotice /></Suspense> : null;
}
