import type { ReactElement } from 'react';
import { useTranslation } from 'react-i18next';
import { useQueries, useQueryClient } from '@tanstack/react-query';
import { isNumberedListing, listingName, listingVenue } from './listingName';
import { quoteKey, quoteQueryOptions } from '@/lib/quotes';

/** The line naming what the agent watches, a numbered listing by its company's name once its quote is cached. */
export function WatchingText({ symbols }: { symbols: readonly string[] }): ReactElement {
  const { t } = useTranslation();
  if (symbols.some(isNumberedListing)) return <NamedWatching symbols={symbols} />;
  return <>{t('chatView:chat.marketWatch.watching', { symbols: symbols.join(', ') })}</>;
}

function NamedWatching({ symbols }: { symbols: readonly string[] }): ReactElement {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const names = useQueries({
    queries: symbols.map((symbol) => ({ ...quoteQueryOptions(queryClient, quoteKey(symbol)), enabled: false })),
    combine: (rows) =>
      symbols
        .map((symbol, i) => {
          const name = listingName(symbol, rows[i]?.data);
          if (!name) return symbol;
          const venue = listingVenue(symbol);
          return venue ? `${name} ${venue}` : name;
        })
        .join(', '),
  });
  return <>{t('chatView:chat.marketWatch.watching', { symbols: names })}</>;
}
