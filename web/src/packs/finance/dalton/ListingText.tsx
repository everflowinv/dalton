import type { ReactElement } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { isNumberedListing, listingName, listingVenue } from './listingName';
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
  return isNumberedListing(props.symbol)
    ? <NumberedListing {...props} />
    : <span className="min-w-0 max-w-full truncate" title={props.symbol}>{props.symbol}</span>;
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
  if (!shown) return <span className="min-w-0 max-w-full truncate" title={symbol}>{symbol}</span>;
  const tail = nameOnly ? listingVenue(symbol) : symbol;
  return (
    <span title={`${shown} ${symbol}`} className="inline-flex max-w-full min-w-0 overflow-hidden items-baseline">
      {/* A long name gives way before the number/venue and the columns after it. */}
      <span className="min-w-0 max-w-[9em] truncate">{shown}</span>
      {tail && <span className="ml-1 shrink-0 text-[0.85em] font-normal text-(--color-text-tertiary)">{tail}</span>}
    </span>
  );
}
