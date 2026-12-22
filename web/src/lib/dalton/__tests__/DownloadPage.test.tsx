import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import {
  buildDownloadCards,
  detectClientOs,
  parseClientReleaseManifest,
} from '../clientDownload';

const SAMPLE_MANIFEST = {
  version: '1.2.3',
  artifacts: {
    'mac-arm64': 'Everflow-1.2.3-arm64.dmg',
    'mac-x64': 'Everflow-1.2.3-x64.dmg',
    'win-x64': 'Everflow-1.2.3-x64.exe',
  },
  files: {
    'mac-arm64': {
      file: 'Everflow-1.2.3-arm64.dmg',
      size: 104857600,
      sha256: '1'.repeat(64),
    },
    'mac-x64': {
      file: 'Everflow-1.2.3-x64.dmg',
      size: 110100480,
      sha256: '2'.repeat(64),
    },
    'win-x64': {
      file: 'Everflow-1.2.3-x64.exe',
      size: 94371840,
      sha256: '3'.repeat(64),
    },
  },
  android: {
    versionName: '1.2.3',
    url: 'Everflow-1.2.3.apk',
    size: 41943040,
    sha256: '4'.repeat(64),
  },
};

function mockUserAgent(userAgent: string, platform: string, maxTouchPoints = 0) {
  Object.defineProperty(window.navigator, 'userAgent', { value: userAgent, configurable: true });
  Object.defineProperty(window.navigator, 'platform', { value: platform, configurable: true });
  Object.defineProperty(window.navigator, 'maxTouchPoints', { value: maxTouchPoints, configurable: true });
}

describe('clientDownload helpers', () => {
  it('detects macOS, Windows, Android, iOS, and unknown platforms', () => {
    const seen = (ua: string, platform: string, touch = 0) => {
      mockUserAgent(ua, platform, touch);
      return detectClientOs();
    };
    expect(seen('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)', 'MacIntel')).toBe('mac');
    expect(seen('Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Win32')).toBe('win');
    expect(seen('Mozilla/5.0 (Linux; Android 14; Pixel 8)', 'Linux armv8l')).toBe('android');
    expect(seen('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', 'iPhone', 5)).toBe('ios');
    expect(seen('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)', 'MacIntel', 5)).toBe('ios');
    expect(seen('Mozilla/5.0 (X11; Linux x86_64)', 'Linux x86_64')).toBe('other');
  });

  it('orders cards with the detected OS first', () => {
    const manifest = parseClientReleaseManifest(SAMPLE_MANIFEST);
    expect(manifest).not.toBeNull();
    expect(buildDownloadCards(manifest, 'win').map((c) => c.id)).toEqual([
      'win-x64',
      'mac-arm64',
      'mac-x64',
      'android',
      'ios',
    ]);
    expect(buildDownloadCards(manifest, 'android').map((c) => c.id)[0]).toBe('android');
    expect(buildDownloadCards(manifest, 'ios').map((c) => c.id)[0]).toBe('ios');
    expect(buildDownloadCards(manifest, 'mac').slice(0, 2).map((c) => c.id)).toEqual(['mac-arm64', 'mac-x64']);
    expect(buildDownloadCards(null, 'mac').map((c) => c.id)).toEqual(['ios']);
  });
});

describe('DownloadPage', () => {
  beforeEach(() => {
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'Acme Research');
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    mockUserAgent('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)', 'MacIntel');
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it('renders all platforms, sizes, instructions, brand name, and collapsible checksums when manifest exists', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify(SAMPLE_MANIFEST), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    );

    const { default: DownloadPage } = await import('../DownloadPage');
    render(
      <MemoryRouter>
        <DownloadPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('download-card-mac-arm64')).toBeInTheDocument();
    });

    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Acme Research');
    expect(screen.getByTestId('download-card-mac-x64')).toBeInTheDocument();
    expect(screen.getByTestId('download-card-win-x64')).toBeInTheDocument();
    expect(screen.getByTestId('download-card-android')).toBeInTheDocument();
    expect(screen.getByTestId('download-card-ios')).toBeInTheDocument();

    // Check download links and formatted sizes.
    const links = screen.getAllByRole('link', { name: /Download/i });
    expect(links.map((a) => a.getAttribute('href'))).toEqual([
      '/downloads/Everflow-1.2.3-arm64.dmg',
      '/downloads/Everflow-1.2.3-x64.dmg',
      '/downloads/Everflow-1.2.3-x64.exe',
      '/downloads/Everflow-1.2.3.apk',
    ]);
    expect(screen.getByText(/100 MB/)).toBeInTheDocument();
    expect(screen.getByText(/40 MB/)).toBeInTheDocument();

    // Checksums start collapsed and reveal on click; copy uses shared copyText helper.
    const clipboardMod = await import('@/lib/clipboard');
    const copySpy = vi.spyOn(clipboardMod, 'copyText').mockResolvedValueOnce(undefined);
    expect(screen.queryByText('1'.repeat(64))).toBeNull();
    fireEvent.click(screen.getByTestId('download-checksum-mac-arm64-toggle'));
    await waitFor(() => {
      expect(screen.getByText('1'.repeat(64))).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('button', { name: /^Copy$/i }));
    await waitFor(() => {
      expect(copySpy).toHaveBeenCalledWith('1'.repeat(64));
    });
  });

  it('orders the current OS card first (Windows and Android)', async () => {
    mockUserAgent('Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Win32');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify(SAMPLE_MANIFEST), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    );

    const { default: DownloadPage } = await import('../DownloadPage');
    const { unmount } = render(
      <MemoryRouter>
        <DownloadPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('download-card-win-x64')).toBeInTheDocument();
    });
    const winCards = screen.getAllByTestId(/^download-card-/);
    expect(winCards[0]).toHaveAttribute('data-testid', 'download-card-win-x64');
    unmount();

    mockUserAgent('Mozilla/5.0 (Linux; Android 14; Pixel 8)', 'Linux armv8l');
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify(SAMPLE_MANIFEST), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    );
    render(
      <MemoryRouter>
        <DownloadPage />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByTestId('download-card-android')).toBeInTheDocument();
    });
    const androidCards = screen.getAllByTestId(/^download-card-/);
    expect(androidCards[0]).toHaveAttribute('data-testid', 'download-card-android');
  });

  it('shows only the empty notice and iPhone instructions when manifest is missing', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response('Not found', { status: 404 }),
    );

    const { default: DownloadPage } = await import('../DownloadPage');
    render(
      <MemoryRouter>
        <DownloadPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/not been published/i);
    });
    expect(screen.getByTestId('download-card-ios')).toBeInTheDocument();
    expect(screen.queryByTestId('download-card-mac-arm64')).toBeNull();
    expect(screen.queryByTestId('download-card-win-x64')).toBeNull();
    expect(screen.queryByTestId('download-card-android')).toBeNull();
  });

  it('redirects Core builds to VITE_DOWNLOAD_URL without fetching /downloads/latest.json', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_DOWNLOAD_URL', 'https://example.com/apps');
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    vi.doMock('@/components/ExternalRedirect', () => ({
      ExternalRedirect: ({ to }: { to: string }) => <div data-testid="external-redirect">{to}</div>,
    }));

    const { default: DownloadPage } = await import('../DownloadPage');
    render(
      <MemoryRouter>
        <DownloadPage />
      </MemoryRouter>,
    );

    expect(screen.getByTestId('external-redirect')).toHaveTextContent('https://example.com/apps');
    expect(fetchSpy).not.toHaveBeenCalled();
    vi.doUnmock('@/components/ExternalRedirect');
  });
});
