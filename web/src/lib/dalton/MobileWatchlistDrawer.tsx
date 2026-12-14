import React from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Dialog, DialogClose, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { useSheetSwipeHold } from './sheetSwipeHold';
import { preventEscapeInsideAttr } from './quoteListEscape';

export interface MobileWatchlistDrawerProps {
  open: boolean;
  title: string;
  escapeGuardAttr?: string;
  onClose: () => void;
  children: React.ReactNode;
}

/**
 * Mobile watchlist/holdings bottom sheet rendered via Dialog above BottomTabBar (z-1000).
 * Keeps vertical scrolling enabled and shields inner scroll from sheet swipe-to-dismiss.
 */
export function MobileWatchlistDrawer({
  open,
  title,
  escapeGuardAttr,
  onClose,
  children,
}: MobileWatchlistDrawerProps): React.ReactElement {
  const { t } = useTranslation();
  const swipeHold = useSheetSwipeHold(true);

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        className="max-w-none h-[min(80dvh,calc(var(--visual-viewport-height,100dvh)-1rem))] p-0 gap-0 border-x-0 border-b-0 [&>[data-slot=sheet-body]]:flex [&>[data-slot=sheet-body]]:flex-col [&>[data-slot=sheet-body]]:gap-0 [&>[data-slot=sheet-body]]:px-0 [&>[data-slot=sheet-body]]:pb-[max(0.75rem,env(safe-area-inset-bottom))] [&>[data-slot=sheet-body]]:overflow-y-auto"
        style={{
          backgroundColor: 'var(--color-bg-card)',
          borderColor: 'var(--color-border-muted)',
        }}
        onEscapeKeyDown={escapeGuardAttr ? (e) => preventEscapeInsideAttr(e, escapeGuardAttr) : undefined}
      >
        <div
          className="flex items-center justify-between px-3 py-1.5 border-b shrink-0"
          style={{ borderColor: 'var(--color-border-muted)' }}
        >
          <DialogTitle className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
            {title}
          </DialogTitle>
          <DialogClose asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t('common.close')}
              className="tap-target h-7 w-7 text-(--color-text-secondary)"
            >
              <X className="h-4 w-4" />
            </Button>
          </DialogClose>
        </div>
        <div className="flex-1 min-h-0 flex flex-col overflow-y-auto" {...swipeHold}>
          {children}
        </div>
      </DialogContent>
    </Dialog>
  );
}
