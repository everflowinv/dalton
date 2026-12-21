import type { ReactNode } from 'react';
import { Check, House } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { DropdownMenuItem } from '@/components/ui/dropdown-menu';
import { usePinPageAsDashboard } from '@/lib/dashboards';
import type { PageMenuActionProps } from '@/lib/dalton/pageMenuAction';
import { useWorkspaceFolders } from '@/pages/ChatAgent/contexts/WorkspaceContext';

/**
 * Mobile overflow menu offer for pinning the framed HTML file as the dashboard.
 * Mounted outside `DropdownMenuContent` so `usePinPageAsDashboard` and its
 * `pending` state survive closing and reopening the menu.
 */
export function PinPageMenuOffer({
  page,
  children,
}: {
  page: PageMenuActionProps;
  children: (item: ReactNode) => ReactNode;
}): ReactNode {
  const { t } = useTranslation();
  const root = useWorkspaceFolders()?.rootDir;
  const pin = usePinPageAsDashboard(
    page.path,
    { workspaceId: page.workspaceId, threadId: page.threadId ?? null },
    root,
  );
  return children(
    <DropdownMenuItem
      disabled={pin.pending || Boolean(page.disabled)}
      onSelect={pin.pinIt}
      data-testid="file-header-mobile-pin-dashboard"
    >
      <House
        className="h-3.5 w-3.5"
        style={pin.pinned ? { color: 'var(--color-accent-primary)' } : undefined}
      />
      <span className="flex-1">
        {pin.pinned ? t('customDashboard:isDashboard') : t('customDashboard:setAsDashboard')}
      </span>
      {pin.pinned && <Check className="h-3.5 w-3.5" />}
    </DropdownMenuItem>,
  );
}
