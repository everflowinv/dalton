/**
 * The market watch's chip in the composer's tray as drawn: its control,
 * opening the Status panel's watch, and the tickers in its tight face.
 */
import { MoveMark } from '@/components/ui/move-mark';
import { ListingText } from '@/packs/finance/dalton/ListingText'; // DALTON-HOOK(listing-names)
import { changeDirection, directionTone } from '@/lib/priceMove';
import { FaceButton } from '@/pages/ChatAgent/components/chatView/FaceButton';
import type { ChipProps } from '@/pages/ChatAgent/components/chatView/trayChips';
import type { ThreadQuote } from './threadQuotesContext';

/**
 * A ticker and the way its day moved, drawn: the arrow carries the direction
 * without the color, and its color carries it at a glance. A move under the
 * one place the tight chip would print reads as flat; a ticker with no quote
 * yet stands alone.
 */
export function MarkedTicker({ symbol, quote }: { symbol: string; quote: ThreadQuote | undefined }) {
  const dir = quote?.pct != null ? changeDirection(quote.pct, 1) : null;
  return (
    // DALTON-HOOK(listing-names): let the listing name shrink before the direction mark
    <span aria-hidden="true" className="flex min-w-0 items-center gap-0.5">
      <span className="flex min-w-0 font-medium" style={{ color: 'var(--color-text-secondary)' }}><ListingText symbol={symbol} nameOnly /></span>
      {dir === 'up' || dir === 'down' ? (
        <span className="flex shrink-0" style={{ color: directionTone(dir) }}><MoveMark dir={dir} /></span>
      ) : dir === 'flat' ? (
        <span className="shrink-0" style={{ color: 'var(--color-text-tertiary)' }}>·</span>
      ) : null}
    </span>
  );
}

/** The tickers the agent is live-stamping, opening their live prices in the Status panel. */
export function WatchChip({ face, status }: ChipProps<'watch'>) {
  return <FaceButton face={face} onClick={() => status.onOpenStatus('watch')} />;
}
