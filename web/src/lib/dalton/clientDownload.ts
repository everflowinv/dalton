import { clientOs } from '@/lib/clientOs';

export const DOWNLOAD_MANIFEST_URL = '/downloads/latest.json';

export interface ReleaseFileInfo {
  file: string;
  size: number;
  sha256: string;
}

export interface AndroidReleaseInfo {
  versionName: string;
  url: string;
  sha256: string;
  size: number;
}

export interface ClientReleaseManifest {
  version: string;
  artifacts: Record<string, string>;
  files: Record<string, ReleaseFileInfo>;
  android?: AndroidReleaseInfo;
}

export type ClientOs = 'mac' | 'win' | 'android' | 'ios' | 'other';
export type DownloadCardId = 'mac-arm64' | 'mac-x64' | 'win-x64' | 'win-arm64' | 'android' | 'ios';

export interface DownloadCardItem {
  id: DownloadCardId;
  os: Exclude<ClientOs, 'other'>;
  version: string | null;
  href: string | null;
  filename: string | null;
  size: number | null;
  sha256: string | null;
  recommended: boolean;
}

/** Upstream's `clientOs`, with the phones it leaves at `other`. */
export function detectClientOs(): ClientOs {
  const ua = navigator.userAgent;
  if (/Android/i.test(ua)) return 'android';
  if (/iPhone|iPad|iPod/i.test(ua) || (/Mac/i.test(navigator.platform) && navigator.maxTouchPoints > 1)) return 'ios';
  const os = clientOs();
  return os === 'windows' ? 'win' : os;
}

export function resolveDownloadHref(fileOrUrl: string): string | null {
  const trimmed = fileOrUrl.trim();
  if (!trimmed) return null;
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  if (trimmed.includes('..') || trimmed.includes('/') || trimmed.includes('\\')) return null;
  return `/downloads/${encodeURIComponent(trimmed)}`;
}

export function parseClientReleaseManifest(raw: unknown): ClientReleaseManifest | null {
  if (!raw || typeof raw !== 'object') return null;
  const data = raw as Partial<ClientReleaseManifest>;
  if (typeof data.version !== 'string' || !data.version) return null;
  const artifacts = data.artifacts ?? {};
  const files = data.files ?? {};
  const android = data.android;
  if (Object.keys(artifacts).length === 0 && !android) return null;
  return { version: data.version, artifacts, files, android };
}

const DEFAULT_ORDER: readonly DownloadCardId[] = [
  'mac-arm64',
  'mac-x64',
  'win-x64',
  'win-arm64',
  'android',
  'ios',
];

function cardOsOf(id: DownloadCardId): Exclude<ClientOs, 'other'> {
  if (id === 'mac-arm64' || id === 'mac-x64') return 'mac';
  if (id === 'win-x64' || id === 'win-arm64') return 'win';
  return id;
}

export function buildDownloadCards(
  manifest: ClientReleaseManifest | null,
  currentOs: ClientOs,
): DownloadCardItem[] {
  const iosCard: DownloadCardItem = {
    id: 'ios',
    os: 'ios',
    version: null,
    href: null,
    filename: null,
    size: null,
    sha256: null,
    recommended: currentOs === 'ios',
  };

  if (!manifest) return [iosCard];

  const items: DownloadCardItem[] = [];
  for (const id of DEFAULT_ORDER) {
    if (id === 'ios') {
      items.push(iosCard);
      continue;
    }
    if (id === 'android') {
      if (!manifest.android) continue;
      const href = resolveDownloadHref(manifest.android.url);
      if (!href) continue;
      items.push({
        id: 'android',
        os: 'android',
        version: manifest.android.versionName,
        href,
        filename: manifest.android.url,
        size: manifest.android.size,
        sha256: manifest.android.sha256,
        recommended: currentOs === 'android',
      });
      continue;
    }
    const artifact = manifest.artifacts[id];
    if (!artifact) continue;
    const fileMeta = manifest.files[id];
    const filename = fileMeta?.file ?? artifact;
    const href = resolveDownloadHref(filename);
    if (!href) continue;
    const os = cardOsOf(id);
    items.push({
      id,
      os,
      version: manifest.version,
      href,
      filename,
      size: fileMeta?.size ?? null,
      sha256: fileMeta?.sha256 ?? null,
      recommended: currentOs === os,
    });
  }

  if (currentOs === 'other') return items;

  const preferred = items.filter((item) => item.os === currentOs);
  const rest = items.filter((item) => item.os !== currentOs);
  return [...preferred, ...rest];
}
