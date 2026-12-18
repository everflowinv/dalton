import { describe, it, expect } from 'vitest';
import { consumeMarketReturnReveal, marketReturnRevealKey } from '../marketReturnReveal';

describe('marketReturnRevealKey', () => {
  it('gives aliases of one ticker the same key', () => {
    expect(marketReturnRevealKey('600519.SS', '/w')).toBe(marketReturnRevealKey('600519.SH', '/w'));
  });

  it('does not re-reveal when the same stock is re-selected under another spelling', () => {
    const ref = { current: marketReturnRevealKey('600519.SS', '/w') };
    expect(consumeMarketReturnReveal(ref, '600519.SH', '/w')).toBe(false);
    expect(consumeMarketReturnReveal(ref, 'AAPL', '/w')).toBe(true);
  });

  it('has no key without returnTo', () => {
    expect(marketReturnRevealKey('AAPL', null)).toBeNull();
  });
});
