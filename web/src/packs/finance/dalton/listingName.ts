/**
 * What a list prints for a listing whose symbol is an exchange number:
 * `600519.SH` and `7203.T` say nothing to a reader, so the company's name
 * leads and the number follows. A lettered symbol stays as it is.
 */
import { resolveDualName } from '@/lib/displayName';

/** The names a quote row carries, in the wire's spelling. */
export interface ListingNames {
  name?: string | null;
  name_local?: string | null;
  name_en?: string | null;
}

/** `600519.SH`, `0700.HK`, `7203.T`, `285A.T`, `005930.KS`. */
const NUMBERED = /^\d[0-9A-Z]{3,5}\.[A-Z]{1,3}$/i;

export function isNumberedListing(symbol: string): boolean {
  return NUMBERED.test(symbol);
}

/** The legal form a company's English name ends in, which a row has no room for. */
const LEGAL_FORM = /[\s,]+(?:&\s*)?(?:co\.?,?\s*ltd|corporation|corp|incorporated|inc|company|co|limited|ltd|plc|holdings|group|kabushiki kaisha)\.?$/i;

function shortName(name: string): string {
  let short = name.trim();
  for (let next = short.replace(LEGAL_FORM, ''); next && next !== short; next = short.replace(LEGAL_FORM, '')) short = next;
  return short;
}

/** The exchange suffix after the last dot (`601318.SH` → `SH`), or empty when absent. */
export function listingVenue(symbol: string): string {
  const dot = symbol.lastIndexOf('.');
  return dot > 0 ? symbol.slice(dot + 1) : '';
}

/** The short company name to print for a numbered listing, or null to print the symbol. */
export function listingName(symbol: string, names: ListingNames | null | undefined): string | null {
  if (!names || !isNumberedListing(symbol)) return null;
  const { primary, named } = resolveDualName({ name: names.name, nameLocal: names.name_local, nameEn: names.name_en }, symbol);
  return named ? shortName(primary) : null;
}
