import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const toastMock = vi.hoisted(() => {
  const dismiss = vi.fn();
  const toast = vi.fn((_options: unknown) => ({ id: 'toast-1', dismiss, update: vi.fn() }));
  return { toast, dismiss };
});

vi.mock('@/components/ui/use-toast', () => ({
  toast: toastMock.toast,
}));

vi.mock('@/i18n', () => ({
  default: {
    t: (key: string, opts?: Record<string, string>) => {
      if (key === 'dalton.saveFile.ready') return `${opts?.name ?? ''} is ready to save.`;
      if (key === 'dalton.saveFile.action') return 'Save file';
      return key;
    },
  },
}));

import { runAuthResets } from '@/lib/authResets';
import { downloadBlob } from '../../inertUrl';
import {
  isStandaloneDisplayMode,
  shareUrlNative,
  tryShareDownloadedBlob,
} from '../iosStandaloneShare';

const IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148';
const DESKTOP_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36';

function mockEnvironment({
  standalone,
  userAgent,
  share,
  canShare,
}: {
  standalone: boolean;
  userAgent: string;
  share?: (data?: ShareData) => Promise<void>;
  canShare?: (data?: ShareData) => boolean;
}) {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: query === '(display-mode: standalone)' ? standalone : false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  });
  Object.defineProperty(navigator, 'standalone', { configurable: true, value: standalone });
  Object.defineProperty(navigator, 'userAgent', { configurable: true, value: userAgent });
  Object.defineProperty(navigator, 'platform', { configurable: true, value: 'iPhone' });
  Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: 5 });
  Object.defineProperty(navigator, 'share', { configurable: true, value: share });
  Object.defineProperty(navigator, 'canShare', { configurable: true, value: canShare });
}

describe('iosStandaloneShare', () => {
  const createObjectURL = vi.fn(() => 'blob:mock-url');
  const revokeObjectURL = vi.fn();
  const anchorClick = vi.fn();

  beforeEach(() => {
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    HTMLAnchorElement.prototype.click = anchorClick;
    mockEnvironment({ standalone: false, userAgent: DESKTOP_UA });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.clearAllMocks();
  });

  it('detects standalone display mode', () => {
    expect(isStandaloneDisplayMode()).toBe(false);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA });
    expect(isStandaloneDisplayMode()).toBe(true);
  });

  it('uses navigator.share({ files }) in iOS standalone mode when supported', async () => {
    const share = vi.fn().mockResolvedValue(undefined);
    const canShare = vi.fn().mockReturnValue(true);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share, canShare });

    downloadBlob(new Blob(['hello'], { type: 'application/pdf' }), 'report.pdf');
    await Promise.resolve();

    expect(canShare).toHaveBeenCalledTimes(1);
    expect(share).toHaveBeenCalledTimes(1);
    const passedFile = share.mock.calls[0][0].files[0] as File;
    expect(passedFile.name).toBe('report.pdf');
    expect(passedFile.type).toBe('application/pdf');
    expect(toastMock.toast).not.toHaveBeenCalled();
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('does not fall back to anchor download when user cancels the share sheet', async () => {
    const abortErr = new DOMException('Cancelled', 'AbortError');
    const share = vi.fn().mockRejectedValue(abortErr);
    const canShare = vi.fn().mockReturnValue(true);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share, canShare });

    downloadBlob(new Blob(['hello'], { type: 'text/plain' }), 'notes.txt');
    await new Promise((r) => setTimeout(r, 0));

    expect(share).toHaveBeenCalledTimes(1);
    expect(toastMock.toast).not.toHaveBeenCalled();
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('shows a retry toast on NotAllowedError and re-shares the same file on click', async () => {
    const notAllowed = new DOMException('User activation expired', 'NotAllowedError');
    const share = vi.fn()
      .mockRejectedValueOnce(notAllowed)
      .mockResolvedValueOnce(undefined);
    const canShare = vi.fn().mockReturnValue(true);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share, canShare });

    downloadBlob(new Blob(['<html></html>'], { type: 'text/html' }), 'widget');
    await vi.waitFor(() => expect(toastMock.toast).toHaveBeenCalledTimes(1));

    expect(share).toHaveBeenCalledTimes(1);
    expect(anchorClick).not.toHaveBeenCalled();
    expect(toastMock.toast).toHaveBeenCalledTimes(1);
    const toastArg = toastMock.toast.mock.calls[0][0] as unknown as {
      description: string;
      pinned: boolean;
      action: ReactElement<{ onClick: () => void; altText: string }>;
    };
    expect(toastArg.pinned).toBe(true);
    expect(toastArg.description).toBe('widget.html is ready to save.');
    expect(toastArg.action.props.altText).toBe('Save file');

    toastArg.action.props.onClick();
    await new Promise((r) => setTimeout(r, 0));

    expect(toastMock.dismiss).toHaveBeenCalledTimes(1);
    expect(share).toHaveBeenCalledTimes(2);
    const firstFile = share.mock.calls[0][0].files[0] as File;
    const secondFile = share.mock.calls[1][0].files[0] as File;
    expect(secondFile).toBe(firstFile);
    expect(secondFile.name).toBe('widget.html');
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('falls back to anchor download when the retry share fails with a non-abort error', async () => {
    const share = vi.fn()
      .mockRejectedValueOnce(new DOMException('Expired', 'NotAllowedError'))
      .mockRejectedValueOnce(new DOMException('Failed', 'InvalidStateError'));
    const canShare = vi.fn().mockReturnValue(true);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share, canShare });

    downloadBlob(new Blob(['hello'], { type: 'text/plain' }), 'notes.txt');
    await vi.waitFor(() => expect(toastMock.toast).toHaveBeenCalledTimes(1));

    const toastArg = toastMock.toast.mock.calls[0][0] as unknown as {
      action: ReactElement<{ onClick: () => void }>;
    };
    toastArg.action.props.onClick();
    await new Promise((r) => setTimeout(r, 0));

    expect(anchorClick).toHaveBeenCalledTimes(1);
  });

  it('takes every save prompt away when the account signs out', async () => {
    const share = vi.fn().mockRejectedValue(new DOMException('Expired', 'NotAllowedError'));
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share, canShare: vi.fn().mockReturnValue(true) });

    const dismissals = [vi.fn(), vi.fn()];
    dismissals.forEach((dismiss, i) => toastMock.toast.mockReturnValueOnce({ id: `t${i}`, dismiss, update: vi.fn() }));
    downloadBlob(new Blob(['x']), 'x.txt');
    await vi.waitFor(() => expect(toastMock.toast).toHaveBeenCalledTimes(1));
    downloadBlob(new Blob(['y']), 'y.txt');
    await vi.waitFor(() => expect(toastMock.toast).toHaveBeenCalledTimes(2));
    runAuthResets();
    dismissals.forEach((dismiss) => expect(dismiss).toHaveBeenCalledTimes(1));

    const toastArg = toastMock.toast.mock.calls[0][0] as unknown as { action: ReactElement<{ onClick: () => void }> };
    toastArg.action.props.onClick();
    expect(share).toHaveBeenCalledTimes(2);
  });

  it('falls back to anchor download when canShare returns false', () => {
    const share = vi.fn().mockResolvedValue(undefined);
    const canShare = vi.fn().mockReturnValue(false);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share, canShare });

    downloadBlob(new Blob(['hello'], { type: 'text/plain' }), 'notes.txt');

    expect(share).not.toHaveBeenCalled();
    expect(anchorClick).toHaveBeenCalledTimes(1);
  });

  it('falls back to anchor download outside iOS standalone mode', () => {
    const share = vi.fn().mockResolvedValue(undefined);
    const canShare = vi.fn().mockReturnValue(true);
    mockEnvironment({ standalone: false, userAgent: IPHONE_UA, share, canShare });

    expect(tryShareDownloadedBlob(new Blob(['x']), 'x.txt')).toBeNull();
    downloadBlob(new Blob(['x'], { type: 'text/plain' }), 'x.txt');
    expect(share).not.toHaveBeenCalled();
    expect(anchorClick).toHaveBeenCalledTimes(1);
  });

  it('shares URL natively and ignores AbortError', async () => {
    const share = vi.fn().mockResolvedValue(undefined);
    mockEnvironment({ standalone: true, userAgent: IPHONE_UA, share });
    expect(await shareUrlNative('https://app.example.com/s/abc', 'Report')).toBe(true);
    expect(share).toHaveBeenCalledWith({ title: 'Report', url: 'https://app.example.com/s/abc' });

    share.mockRejectedValueOnce(new DOMException('Cancelled', 'AbortError'));
    expect(await shareUrlNative('https://app.example.com/s/abc')).toBe(true);
  });

  it('scopes standalone safe-area CSS, stacks existing paddings, and fits wizard-shell on coarse pointers', () => {
    const pwaCss = readFileSync(resolve(__dirname, '../pwaStandalone.css'), 'utf8');
    expect(pwaCss).toContain('@media (display-mode: standalone) and (max-width: 767px)');
    expect(pwaCss).toContain('html:not(.desktop-mac) .app-layout');
    expect(pwaCss).toContain('.pf-shell > .mobile-panel-overlay');
    expect(pwaCss).toContain('padding-bottom: env(safe-area-inset-bottom, 0px);');
    expect(pwaCss).toContain('calc(3rem + env(safe-area-inset-top, 0px))');
    expect(pwaCss).toContain('calc(1.5rem + env(safe-area-inset-top, 0px))');
    expect(pwaCss).toContain('calc(var(--login-frame-gap) + env(safe-area-inset-top, 0px))');

    const wizardCss = readFileSync(resolve(__dirname, '../wizardMobile.css'), 'utf8');
    expect(wizardCss).toContain('@media (any-pointer: coarse)');
    expect(wizardCss).not.toContain('max-width: 767px');
    expect(wizardCss).toContain('html .wizard-shell');
    expect(wizardCss).toContain('var(--visual-viewport-height, 100dvh)');
    expect(wizardCss).toContain('var(--visual-viewport-offset-top, 0px)');
  });
});
