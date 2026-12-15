// @vitest-environment node
import { describe, expect, it } from 'vitest';
import { TOOLBAR_HEIGHT, fullscreenHeight, fullscreenLayout } from '../fullscreenSize';

const LAPTOP = { width: 1280, height: 800 };
const LARGE = { width: 1600, height: 1000 };
const PHONE = { width: 375, height: 812 };

describe('fullscreenLayout', () => {
  it('enlarges a bubble-width chart one and a half times, keeping its layout', () => {
    const layout = fullscreenLayout({ width: 562, height: 278 }, LAPTOP);
    expect(layout).toMatchObject({ layoutWidth: 562, zoom: 1.5, width: 885 });
    expect(fullscreenHeight(layout, 278)).toEqual({ height: TOOLBAR_HEIGHT + 32 + 2 + 417, scrolls: false });
  });

  it('lays a flat widget out narrower rather than drawing a strip', () => {
    // 768 x 250 is 3:1; at 600 wide (2.4:1) its fixed-height chart keeps 250.
    const layout = fullscreenLayout({ width: 768, height: 250 }, LARGE);
    expect(layout.layoutWidth).toBe(600);
    expect(layout.zoom).toBe(1.5);
    expect(layout.width).toBe(942);
  });

  it('never exceeds 1200 wide or 900 tall, however large the window', () => {
    const layout = fullscreenLayout({ width: 900, height: 600 }, { width: 2560, height: 1440 });
    expect(layout.width).toBeLessThanOrEqual(1200);
    expect(layout.maxHeight).toBe(900);
    expect(fullscreenHeight(layout, 600).height).toBeLessThanOrEqual(900);
  });

  it('keeps a widget too tall for the room at its own size, and scrolls it', () => {
    const layout = fullscreenLayout({ width: 562, height: 1500 }, LAPTOP);
    expect(layout.zoom).toBe(1);
    expect(layout.width).toBe(604);
    expect(fullscreenHeight(layout, 1500)).toEqual({ height: 704, scrolls: true });
  });

  it('holds a small widget at the minimum size, so the toolbar keeps its room', () => {
    const layout = fullscreenLayout({ width: 260, height: 80 }, LAPTOP);
    expect(layout.width).toBe(480);
    expect(fullscreenHeight(layout, 80).height).toBe(280);
  });

  // DALTON-HOOK(mobile-web): phone sheet uses tighter margins/padding so iframe stays >= 360px wide
  it('is a sheet across a phone, laid out no wider than the room', () => {
    const layout = fullscreenLayout({ width: 400, height: 300 }, PHONE);
    expect(layout.width).toBe(367);
    expect(layout.zoom).toBe(1);
    expect(layout.layoutWidth).toBe(361);

    const widePhone = fullscreenLayout({ width: 400, height: 300 }, { width: 390, height: 844 });
    expect(widePhone.width).toBe(382);
    expect(widePhone.zoom).toBe(1);
    expect(widePhone.layoutWidth).toBe(376);
  });

  // DALTON-HOOK(mobile-web): bottom safe-area inset feeds layout padding, dialog height and scroll threshold
  it('factors bottom safe-area inset into phone height and scroll calculation', () => {
    const base = fullscreenLayout({ width: 400, height: 670 }, { width: 390, height: 844, safeAreaBottom: 0 });
    const withInset = fullscreenLayout({ width: 400, height: 670 }, { width: 390, height: 844, safeAreaBottom: 34 });
    expect(base.pad.bottom).toBe(8);
    expect(withInset.pad.bottom).toBe(34);
    // maxHeight = floor(844 * 0.88) = 742; 670 + 44 + 6 + 2 = 722 (+8 = 730 <= 742; +34 = 756 > 742)
    expect(fullscreenHeight(base, 670)).toEqual({ height: 730, scrolls: false });
    expect(fullscreenHeight(withInset, 670)).toEqual({ height: 742, scrolls: true });
  });
});
