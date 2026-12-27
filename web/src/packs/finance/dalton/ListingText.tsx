import type { ReactElement } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { isNumberedListing, listingName } from './listingName';
import { quoteKey, quoteQueryOptions } from '@/lib/quotes';

interface ListingTextProps {
  symbol: string;
  /** A name the list already holds, printed until the quote brings one. */
  name?: string | null;
  /** Drop the number after the name, where a line has room for one of them. */
  nameOnly?: boolean;
}

/** A symbol as a list prints it: `贵州茅台 600519.SH` for a numbered listing, else the symbol. */
export function ListingText(props: ListingTextProps): ReactElement {
  return isNumberedListing(props.symbol) ? <NumberedListing {...props} /> : <span title={props.symbol}>{props.symbol}</span>;
}

/** Reads the name off the quote its list already keeps in the cache; asks for nothing itself. */
function NumberedListing({ symbol, name, nameOnly = false }: ListingTextProps): ReactElement {
  const queryClient = useQueryClient();
  const { data: quoted } = useQuery({
    ...quoteQueryOptions(queryClient, quoteKey(symbol)),
    enabled: false,
    select: (row) => listingName(symbol, row),
  });
  const shown = quoted ?? listingName(symbol, { name });
  if (!shown) return <span title={symbol}>{symbol}</span>;
  return (
    <span title={`${shown} ${symbol}`}>
      {/* A long name gives way before the number and the columns after it. */}
      <span className="inline-block max-w-[9em] truncate align-bottom">{shown}</span>
      {!nameOnly && <span className="ml-1 text-[0.85em] font-normal text-(--color-text-tertiary)">{symbol}</span>}
    </span>
  );
}
