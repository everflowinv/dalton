/** Whether a watchlist item is an unlisted company, which has no market quote. */
export function isPrivateInstrument(item: { instrument_type?: unknown }): boolean {
  return String(item.instrument_type ?? '').trim().toLowerCase() === 'private';
}
