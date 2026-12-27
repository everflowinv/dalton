import { describe, expect, it } from 'vitest';
import { isNumberedListing, listingName } from '../listingName';

describe('listingName', () => {
  it('names only listings whose symbol is an exchange number', () => {
    for (const s of ['600519.SH', '300454.SZ', '0700.HK', '7203.T', '285A.T', '005930.KS', '2330.TW']) {
      expect(isNumberedListing(s)).toBe(true);
    }
    for (const s of ['AAPL', 'BRK.B', 'SAP.DE', 'GSPC', 'BTC-USD', '']) expect(isNumberedListing(s)).toBe(false);
    expect(listingName('AAPL', { name: 'Apple Inc.' })).toBeNull();
  });

  it('leads with the local name', () => {
    expect(listingName('0700.HK', { name: 'Tencent Holdings Limited', name_local: '腾讯控股', name_en: null })).toBe('腾讯控股');
  });

  it.each([
    ['Toyota Motor Corporation', 'Toyota Motor'],
    ['Samsung Electronics Co., Ltd.', 'Samsung Electronics'],
    ['SK hynix Inc.', 'SK hynix'],
    ['Zhejiang Century Huatong Group Co.,Ltd', 'Zhejiang Century Huatong'],
    ['Mitsubishi UFJ Financial Group, Inc.', 'Mitsubishi UFJ Financial'],
    ['Advantest', 'Advantest'],
  ])('drops the legal form of %s', (name, short) => {
    expect(listingName('7203.T', { name_en: name })).toBe(short);
  });

  it('has nothing to print without a name, or with one that repeats the symbol', () => {
    expect(listingName('7203.T', null)).toBeNull();
    expect(listingName('7203.T', { name: '7203.T' })).toBeNull();
  });
});
