import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { canBeginMcpOAuth } from '@/lib/desktop';

vi.mock('@/lib/desktop', () => ({
  canBeginMcpOAuth: vi.fn<typeof canBeginMcpOAuth>(() => false),
}));

describe('DesktopDownloadLink & NativeOnlyNote in Dalton build', () => {
  afterEach(() => {
    delete window.langalphaDesktop;
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it('links to /download in Everflow browser builds', async () => {
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.resetModules();

    const { DesktopDownloadLink, NativeOnlyNote } = await import('../components/DesktopDownloadLink');
    render(
      <>
        <DesktopDownloadLink />
        <NativeOnlyNote id="native-note" />
      </>,
    );

    const links = screen.getAllByRole('link');
    expect(links.length).toBeGreaterThan(0);
    for (const link of links) {
      expect(link).toHaveAttribute('href', '/download');
    }
    expect(document.getElementById('native-note')).toBeInTheDocument();
  });

  it('renders no download link inside the desktop shell', async () => {
    window.langalphaDesktop = { version: '1.0.0', platform: 'darwin' };
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { DesktopDownloadLink, NativeOnlyNote } = await import('../components/DesktopDownloadLink');
    const { container } = render(
      <>
        <DesktopDownloadLink />
        <NativeOnlyNote id="native-note" />
      </>,
    );

    expect(screen.queryByRole('link')).toBeNull();
    expect(container.querySelector('a')).toBeNull();
    expect(document.getElementById('native-note')).toBeInTheDocument();
  });
});
