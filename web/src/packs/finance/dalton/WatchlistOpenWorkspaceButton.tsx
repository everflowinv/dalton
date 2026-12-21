import React from 'react';
import { FolderOpen } from 'lucide-react';
import { useTranslation } from 'react-i18next';

interface WatchlistOpenWorkspaceButtonProps {
  ticker: string;
  workspaceId: string;
  /** Phones get a tap-sized button in its own slot; desktop keeps the inline icon. */
  mobile: boolean;
  onOpenWorkspace?: (workspaceId: string) => void;
}

/** The watchlist row's "open workspace" button, one implementation for both layouts. */
export function WatchlistOpenWorkspaceButton({
  ticker,
  workspaceId,
  mobile,
  onOpenWorkspace,
}: WatchlistOpenWorkspaceButtonProps): React.ReactElement {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-testid={`watchlist-open-workspace-${ticker}`}
      aria-label={t('marketView:watchlist.openWorkspace')}
      title={t('marketView:watchlist.openWorkspace')}
      onClick={(e) => {
        e.stopPropagation();
        onOpenWorkspace?.(workspaceId);
      }}
      className={mobile
        ? 'inline-flex items-center justify-center h-8 w-8 rounded hover:bg-(--color-bg-hover) shrink-0'
        : 'p-0.5 rounded hover:bg-(--color-bg-hover)'}
      style={{ color: 'var(--color-text-tertiary)' }}
    >
      <FolderOpen className={mobile ? 'h-3.5 w-3.5' : 'h-3 w-3'} />
    </button>
  );
}
