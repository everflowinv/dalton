import React from 'react';
import { TickerLabel } from '@/components/TickerLogo';
import { ListingText } from '@/packs/finance/dalton/ListingText'; // DALTON-HOOK(listing-names)
import { useTranslation } from 'react-i18next';
import { useLocale } from '@/hooks/useLocale';
import { signedFixed2 } from '@/lib/format';
import { cn } from '@/lib/utils';
import { formatLevel, formatQuoted, type MeterReading } from './price';
import '@/pages/Automations/components/MeterTrack.css';
import './PriceMeter.css';

/** Where the value stands and where it fires, each in the reading's own unit. */
function formatEnds(reading: MeterReading, locale: string): [current: string, threshold: string] {
  const { current, threshold } = reading;
  if (reading.unit === 'pct') return [`${signedFixed2(current, locale)}%`, `${signedFixed2(threshold, locale)}%`];
  return [formatQuoted(current, reading.listed, locale), formatLevel(threshold, reading.listed, locale)];
}

/**
 * Where the watched value sits relative to the line that fires the run. The
 * scale is fitted to the two points with room either side, so the distance
 * reads the same whether the stock trades at 8 or 800; the numbers underneath
 * carry the absolute values.
 */
export function PriceMeter({ reading, symbol }: { reading: MeterReading; symbol: string }) {
  const { t } = useTranslation();
  const locale = useLocale();
  const { current, threshold } = reading;
  const span = Math.abs(threshold - current);
  const floor = reading.unit === 'pct' ? 0.5 : Math.abs(current) * 0.01;
  const pad = Math.max(span * 0.4, floor);
  const lo = Math.min(current, threshold) - pad;
  const hi = Math.max(current, threshold) + pad;
  const pos = (v: number) => ((v - lo) / (hi - lo)) * 100;
  const cur = pos(current);
  const thr = pos(threshold);
  const met = reading.remaining <= 0;
  const [now, fires] = formatEnds(reading, locale);

  return (
    <div className="automation-meter">
      <div className="automation-meter-track" aria-hidden="true">
        {!met && (
          <span
            className="automation-meter-gap"
            style={{ left: `${Math.min(cur, thr)}%`, width: `${Math.abs(thr - cur)}%` }}
          />
        )}
        <span className="automation-meter-threshold" style={{ left: `${thr}%` }} />
        <span className="automation-meter-dot" style={{ left: `${cur}%` }} />
      </div>
      {/* Each number sits at the end of the track its mark is on. */}
      <div className={cn('automation-mono automation-meter-scale', cur > thr && 'flex-row-reverse')}>
        {/* DALTON-HOOK(listing-names): let the listing name shrink before the price or threshold */}
        <span className="flex min-w-0 items-center gap-1">
          <TickerLabel symbol={symbol} className="flex min-w-0 flex-1 items-center text-[var(--color-text-secondary)]"><ListingText symbol={symbol} /></TickerLabel>
          <span className="shrink-0 whitespace-nowrap">{now}</span>
        </span>
        {/* DALTON-HOOK(listing-names): keep the trigger threshold unclipped */}
        <span className="shrink-0 whitespace-nowrap">{t('automation:firesAt', { value: fires })}</span>
      </div>
    </div>
  );
}
