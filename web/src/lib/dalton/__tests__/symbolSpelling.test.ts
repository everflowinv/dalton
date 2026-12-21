// @vitest-environment node
import { describe, expect, it } from 'vitest';
import { DISPLAY_SPELLING_RULES, displaySpelling, usClassShare } from '../symbolSpelling';
import { displaySpelling as exchangesDisplaySpelling, usClassShare as exchangesUsClassShare } from '@/lib/bars/exchanges';

describe('symbolSpelling', () => {
  it('pads HKEX codes to 4 digits', () => {
    expect(displaySpelling('700.HK')).toBe('0700.HK');
    expect(displaySpelling('700.hk')).toBe('0700.HK');
    expect(displaySpelling('00700.HK')).toBe('0700.HK');
    expect(displaySpelling('09988.HK')).toBe('9988.HK');
    expect(displaySpelling('12345.HK')).toBe('12345.HK');
    expect(displaySpelling('0000.HK')).toBe('0000.HK');
  });

  it('canonicalizes Shanghai .SS to .SH and preserves other suffixes', () => {
    expect(displaySpelling('600000.SS')).toBe('600000.SH');
    expect(displaySpelling('600519.ss')).toBe('600519.SH');
    expect(displaySpelling(' 600519.SH ')).toBe('600519.SH');
    expect(displaySpelling('000001.sz')).toBe('000001.SZ');
    expect(displaySpelling('PETR4.sa')).toBe('PETR4.SA');
    expect(displaySpelling('aapl')).toBe('AAPL');
    expect(displaySpelling('^gspc')).toBe('^GSPC');
  });

  it('normalizes US class shares to dashed form and leaves foreign 1-letter suffixes alone', () => {
    expect(displaySpelling('BRK.B')).toBe('BRK-B');
    expect(displaySpelling('brk.b')).toBe('BRK-B');
    expect(displaySpelling('BF-B')).toBe('BF-B');
    expect(displaySpelling('SAP.F')).toBe('SAP.F');
    expect(usClassShare('BRK.B')).toEqual(['BRK', 'B']);
    expect(usClassShare('BF-B')).toEqual(['BF', 'B']);
    expect(usClassShare('SAP.F')).toBeNull();
  });

  it('folds Chinese IME full-width characters and ideographic period', () => {
    expect(displaySpelling('600519．ＳＨ')).toBe('600519.SH');
    expect(displaySpelling('600519。ss')).toBe('600519.SH');
  });

  it('is the single implementation forwarded by lib/bars/exchanges', () => {
    expect(DISPLAY_SPELLING_RULES).toEqual({
      HK: { codeWidth: 4 },
      SS: { displayAs: 'SH' },
    });
    expect(exchangesDisplaySpelling).toBe(displaySpelling);
    expect(exchangesUsClassShare).toBe(usClassShare);
  });
});
