import { lazy, Suspense } from 'react';
import { AnimatePresence } from '@/lib/framer';

const ComputerArchiveModal = lazy(() => import('./ComputerArchiveModal'));

export interface ComputerArchiveLayerProps {
  computerId: string | null;
  workspaceId?: string;
  onClose: () => void;
}

export function ComputerArchiveLayer({ computerId, workspaceId, onClose }: ComputerArchiveLayerProps) {
  return (
    <AnimatePresence propagate>
      {computerId && (
        <Suspense fallback={null}>
          <ComputerArchiveModal
            key={computerId}
            computerId={computerId}
            workspaceId={workspaceId}
            onClose={onClose}
          />
        </Suspense>
      )}
    </AnimatePresence>
  );
}
