/**
 * Canonical ticker display-spelling rules shared between Dalton radar helpers
 * (which must work when no finance pack is built) and `lib/bars/exchanges.ts`.
 *
 * Mirrors the backend's suffix registry (`libs/market-protocol/market_protocol/symbology.py`
 * `display_spelling`). Only venues whose spelling transforms the ticker are listed here.
 */
export interface DisplaySpellingRule {
  /** Digits a numeric code is written at (HKEX collapses 700 / 00700 to 0700). */
  codeWidth?: number;
  /** Canonical suffix this alias is stored, compared and shown as (Shanghai `.SS` -> `.SH`). */
  displayAs?: string;
}

export const DISPLAY_SPELLING_RULES = {
  HK: { codeWidth: 4 },
  SS: { displayAs: 'SH' },
} as const satisfies Record<string, DisplaySpellingRule>;

/**
 * A US class share's stem and class in either spelling (`BRK.B`, `BRK-B`),
 * or null. Only these classes read so: a lone letter after a dot names a venue
 * elsewhere (`SAP.F` is Frankfurt).
 */
export function usClassShare(symbol: string): [string, string] | null {
  const share = /^([A-Z]+)[.-]([ABC])$/.exec(symbol);
  return share ? [share[1], share[2]] : null;
}

/**
 * The spelling a symbol is stored, compared and shown in: trimmed, uppercased,
 * and with its venue suffix and code in our form (`600519.ss` becomes
 * `600519.SH`, `700.HK` becomes `0700.HK`, `BRK.B` becomes `BRK-B`). Mirrors the backend's
 * `display_spelling`, so applying it where a symbol enters the page means
 * every key built from it matches the server's. A Chinese IME's full-width
 * forms fold first, and its ideographic full stop reads as a dot.
 */
export function displaySpelling(symbol: string): string {
  const s = symbol.normalize('NFKC').replace(/。/g, '.').trim().toUpperCase();
  const dotIdx = s.lastIndexOf('.');
  if (dotIdx === -1) {
    const share = usClassShare(s);
    return share ? share.join('-') : s;
  }
  const stem = s.slice(0, dotIdx);
  const suffix = s.slice(dotIdx + 1);
  const rule: DisplaySpellingRule | undefined = (DISPLAY_SPELLING_RULES as Record<string, DisplaySpellingRule>)[suffix];
  if (!rule) {
    const share = usClassShare(s);
    return share ? share.join('-') : s;
  }
  const code =
    rule.codeWidth && /^\d+$/.test(stem)
      ? (stem.replace(/^0+/, '') || '0').padStart(rule.codeWidth, '0')
      : stem;
  return `${code}.${rule.displayAs ?? suffix}`;
}
