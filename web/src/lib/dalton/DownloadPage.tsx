import { useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { Download, Laptop, Monitor, Smartphone } from 'lucide-react';
import { Link, Navigate } from 'react-router';
import { useTranslation } from 'react-i18next';
import { BrandMark } from '@/components/brand/BrandMark';
import { ExternalRedirect } from '@/components/ExternalRedirect';
import { DaltonAdvancedFold } from '@/components/dalton/primitives/DaltonAdvancedFold';
import { DaltonInlineNotice, DaltonLoadingRow, DaltonStatusBadge } from '@/components/dalton/primitives/DaltonStatusBadge';
import { CopyButton } from '@/components/modelAccess/parts';
import { buttonClass } from '@/components/ui/button-class';
import { getBrandName, getIsCoreProfileBuild } from '@/config/brand';
import { subscribePublicConfig } from '@/config/publicConfig';
import { useLocale } from '@/hooks/useLocale';
import { formatBytes } from '@/lib/format';
import {
  DOWNLOAD_MANIFEST_URL,
  buildDownloadCards,
  detectClientOs,
  parseClientReleaseManifest,
  type ClientReleaseManifest,
  type DownloadCardId,
  type DownloadCardItem,
} from './clientDownload';
import { getDaltonDesktopDownloadUrl } from './clientDownloadLink';

type LoadState = 'loading' | 'ready' | 'empty';

function platformIcon(id: DownloadCardId) {
  if (id === 'mac-arm64' || id === 'mac-x64') return Laptop;
  if (id === 'win-x64' || id === 'win-arm64') return Monitor;
  return Smartphone;
}

function platformTitleKey(id: DownloadCardId): string {
  switch (id) {
    case 'mac-arm64':
      return 'dalton:download.platforms.macArm64';
    case 'mac-x64':
      return 'dalton:download.platforms.macX64';
    case 'win-x64':
      return 'dalton:download.platforms.winX64';
    case 'win-arm64':
      return 'dalton:download.platforms.winArm64';
    case 'android':
      return 'dalton:download.platforms.android';
    case 'ios':
      return 'dalton:download.platforms.ios';
  }
}

function installHintKey(id: DownloadCardId): string {
  if (id === 'mac-arm64' || id === 'mac-x64') return 'dalton:download.instructions.mac';
  if (id === 'win-x64' || id === 'win-arm64') return 'dalton:download.instructions.win';
  if (id === 'android') return 'dalton:download.instructions.android';
  return 'dalton:download.instructions.ios';
}

function DownloadCard({ item }: { item: DownloadCardItem }) {
  const { t } = useTranslation();
  const locale = useLocale();
  const Icon = platformIcon(item.id);
  const sizeLabel = item.size !== null ? formatBytes(item.size, locale) : null;

  return (
    <section
      data-testid={`download-card-${item.id}`}
      className="rounded-lg border p-4 sm:p-5"
      style={{
        backgroundColor: 'var(--color-bg-card)',
        borderColor: 'var(--color-border-subtle)',
      }}
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Icon aria-hidden="true" className="h-4 w-4 shrink-0" style={{ color: 'var(--color-text-secondary)' }} />
            <h2 className="text-base font-semibold tracking-tight">{t(platformTitleKey(item.id))}</h2>
            {item.recommended && (
              <DaltonStatusBadge tone="accent" label={t('dalton:download.thisDevice')} />
            )}
          </div>
          {(item.version || sizeLabel) && (
            <p className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
              {[
                item.version ? t('dalton:download.version', { version: item.version }) : null,
                sizeLabel,
              ]
                .filter(Boolean)
                .join(' · ')}
            </p>
          )}
        </div>

        {item.href && (
          <a
            href={item.href}
            download={item.filename ?? undefined}
            className={buttonClass({
              variant: 'default',
              size: 'sm',
              className: 'h-10 sm:h-9 gap-1.5 shrink-0 w-full sm:w-auto',
            })}
          >
            <Download aria-hidden="true" className="h-4 w-4" />
            <span>{t('dalton:download.downloadButton')}</span>
          </a>
        )}
      </div>

      <p className="mt-3 text-sm leading-relaxed" style={{ color: 'var(--color-text-secondary)' }}>
        {t(installHintKey(item.id))}
      </p>

      {item.sha256 && (
        <DaltonAdvancedFold
          className="mt-3"
          label={t('dalton:download.checksumLabel')}
          testId={`download-checksum-${item.id}`}
        >
          <div
            className="rounded border p-3 text-xs space-y-2"
            style={{
              backgroundColor: 'var(--color-bg-page)',
              borderColor: 'var(--color-border-muted)',
            }}
          >
            {item.filename && (
              <div className="break-all" style={{ color: 'var(--color-text-secondary)' }}>
                {item.filename}
              </div>
            )}
            <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
              <code className="font-mono break-all select-all min-w-0 flex-1">
                {item.sha256}
              </code>
              <CopyButton text={item.sha256} className="shrink-0" />
            </div>
          </div>
        </DaltonAdvancedFold>
      )}
    </section>
  );
}

export default function DownloadPage() {
  const { t } = useTranslation();
  const isCore = useSyncExternalStore(subscribePublicConfig, getIsCoreProfileBuild, getIsCoreProfileBuild);
  const brandName = useSyncExternalStore(subscribePublicConfig, getBrandName, getBrandName);
  const [state, setState] = useState<LoadState>('loading');
  const [manifest, setManifest] = useState<ClientReleaseManifest | null>(null);

  const currentOs = useMemo(() => detectClientOs(), []);

  useEffect(() => {
    if (isCore) return;
    let active = true;
    const controller = new AbortController();

    async function load() {
      try {
        const res = await fetch(DOWNLOAD_MANIFEST_URL, {
          cache: 'no-store',
          signal: controller.signal,
        });
        const contentType = res.headers.get('content-type') ?? '';
        if (!res.ok || contentType.includes('text/html')) {
          if (active) {
            setManifest(null);
            setState('empty');
          }
          return;
        }
        const parsed = parseClientReleaseManifest(await res.json());
        if (!active) return;
        setManifest(parsed);
        setState(parsed ? 'ready' : 'empty');
      } catch {
        if (!active) return;
        setManifest(null);
        setState('empty');
      }
    }

    void load();
    return () => {
      active = false;
      controller.abort();
    };
  }, [isCore]);

  if (isCore) {
    const url = getDaltonDesktopDownloadUrl();
    return url ? <ExternalRedirect to={url} /> : <Navigate to="/" replace />;
  }

  const cards = buildDownloadCards(state === 'ready' ? manifest : null, currentOs);

  return (
    <main
      className="h-dvh overflow-y-auto py-8 sm:py-12 px-4 sm:px-6 lg:px-8 pb-[max(2rem,env(safe-area-inset-bottom))]"
      style={{ backgroundColor: 'var(--color-bg-page)', color: 'var(--color-text-primary)' }}
    >
      <article className="mx-auto max-w-3xl">
        <header className="mb-8 sm:mb-10 border-b pb-6" style={{ borderColor: 'var(--color-border-subtle)' }}>
          <Link
            to="/"
            className="inline-flex items-center min-h-9 md:min-h-0 text-sm hover:underline"
            style={{ color: 'var(--color-text-secondary)' }}
          >
            &larr; {t('dalton:download.backTo', { brand: brandName })}
          </Link>
          <div className="mt-4 flex items-center gap-2.5">
            <BrandMark className="h-7 w-7 shrink-0" />
            <h1 className="text-2xl sm:text-3xl font-semibold tracking-tight">
              {t('dalton:download.title', { brand: brandName })}
            </h1>
          </div>
          <p className="mt-2 text-sm" style={{ color: 'var(--color-text-secondary)' }}>
            {t('dalton:download.subtitle', { brand: brandName })}
          </p>
        </header>

        {state === 'loading' ? (
          <DaltonLoadingRow label={t('dalton:common.loading')} />
        ) : (
          <div className="space-y-4">
            {state === 'empty' && (
              <DaltonInlineNotice>{t('dalton:download.notPublished')}</DaltonInlineNotice>
            )}
            {cards.map((item) => (
              <DownloadCard key={item.id} item={item} />
            ))}
          </div>
        )}
      </article>
    </main>
  );
}
