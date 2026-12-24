import React, { Suspense, useEffect } from 'react';
import { useTranslation } from 'react-i18next'; // DALTON-HOOK(i18n)
import { Navigate, useLocation, useParams, useSearchParams } from 'react-router';
import { Loader } from '@/components/ui/loader';
import { driveHref, sectionOf } from '@/lib/driveLinks';
import { renderShareRedirect } from '@/lib/dalton/shareRedirect'; // DALTON-HOOK(monitors)
import { isHtmlFile } from '../ChatAgent/utils/filePaths';
import type { ShareMetadata } from './api';
import { useShareMetadata } from './useShareMetadata';
import { workspaceFilePath } from '../ChatAgent/utils/chatRoutes';
import ShareUnavailable from './ShareUnavailable';
import SharedAppView from './SharedAppView';
import { withCopy } from '@/i18n';
import { resolveShareDocumentTitle } from '@/lib/dalton/shareFileGuard'; // DALTON-HOOK(i18n)
import { usePageTabTitle } from '@/components/PageTabs/usePageTabTitle';
import { cn } from '@/lib/utils';
import { useShareInApp } from './shareInApp';

// A file or app page never loads the chat replay, and an app page never loads
// the file viewers.
// DALTON-HOOK(monitors): SharedChatView and OwnerArtifactView reach PublishDialog ('monitors')
const SharedChatView = React.lazy(withCopy(() => import('./SharedChatView'), [
  'automation', 'bots', 'chatView', 'computers', 'dalton', 'filePanel', 'mcp', 'models', 'monitors', 'org', 'pageViewer', 'plugins', 'publish', 'toolArtifact', 'workspaces', ...__PACK_COPY_SHARED_CHAT__, // DALTON-HOOK(i18n)
]));
const SharedFileView = React.lazy(withCopy(() => import('./SharedFileView'), [
  'chatView', 'filePanel', 'pageViewer', 'toolArtifact',
]));
const SharedPageView = React.lazy(withCopy(() => import('./SharedPageView'), ['dalton', 'filePanel'])); // DALTON-HOOK(shared-ask-agent)
// The owner's own HTML file, live with comments; their other files read as a visitor's do.
const OwnerArtifactView = React.lazy(withCopy(() => import('./OwnerArtifactView'), [
  'chatView', 'filePanel', 'monitors', 'org', 'pageViewer', 'publish', 'workspaces',
]));

function titleOf(data: ShareMetadata): string {
  switch (data.kind) {
    case 'thread':
      return data.title || data.workspace_name;
    case 'file':
      return data.access === 'public' ? data.title || data.name : data.name;
    case 'app':
      return data.title;
    case 'drive':
    case 'workspace':
      return data.name;
    default:
      data satisfies never;
      return '';
  }
}

export function Loading() {
  const inApp = useShareInApp();
  return (
    // DALTON-HOOK(mobile-web): use dynamic viewport height on standalone share loading view
    <div className={cn('flex items-center justify-center', inApp ? 'h-full' : 'min-h-dvh')} style={{ backgroundColor: 'var(--color-bg-page)' }}>
      <Loader size={24} className="text-(--color-text-tertiary)" />
    </div>
  );
}

/**
 * `/s/` (chats) and `/a/` (files and apps). One metadata read decides what
 * the code is and the page hands off to the view for it, so either prefix
 * opens any code, and so does `/shared/` in the app's shell (`SharedInApp`).
 */
export default function SharePage(): React.ReactElement {
  const { t } = useTranslation(); // DALTON-HOOK(i18n)
  const { shareToken = '' } = useParams<{ shareToken: string }>();
  const [search] = useSearchParams();
  const { hash } = useLocation();
  const asVisitor = search.get('as') === 'visitor';
  // An app opened at a page other than its entry: an old preview URL's suffix.
  const path = search.get('path');
  const { data, dataUpdatedAt, isFetching, refused, paused, failed, refetch } = useShareMetadata(shareToken, { asVisitor, path }); // DALTON-HOOK(monitors)

  // DALTON-HOOK(i18n): localize empty shared thread title for document.title
  const title = resolveShareDocumentTitle(data, data ? titleOf(data) : '', t('publish:sharedChat.defaultTitle'));
  usePageTabTitle(title);
  useEffect(() => {
    if (!title) return;
    const previous = document.title;
    document.title = title;
    return () => { document.title = previous; };
  }, [title]);

  if (refused === 'gone') return <ShareUnavailable />;
  if (refused === 'membersOnly') return <ShareUnavailable variant="membersOnly" />;
  // DALTON-HOOK(colleague-access): legacy shared link paused pending owner confirmation (HTTP 503)
  if (paused) return <ShareUnavailable variant="paused" onRetry={refetch} />;
  if (failed) return <ShareUnavailable variant="failed" onRetry={refetch} />;
  if (!data) return <Loading />;
  // DALTON-HOOK(monitors): redirect /a/<code> links for active dashboards once this visit's read settles
  const redirectEl = renderShareRedirect({ data, isFetching, target: 'monitor', loading: <Loading />, unavailable: <ShareUnavailable /> });
  if (redirectEl) return redirectEl;

  switch (data.kind) {
    case 'thread':
      return (
        <Suspense fallback={<Loading />}>
          <SharedChatView
            key={shareToken}
            shareToken={shareToken}
            access={data.grant}
            metadata={data}
            refreshStamp={dataUpdatedAt}
            onPermissionForbidden={refetch}
          />
        </Suspense>
      );
    case 'file':
      return (
        <Suspense fallback={<Loading />}>
          {data.access === 'public'
            ? (
              <SharedPageView
                key={shareToken}
                code={shareToken}
                metadata={data}
                onStale={refetch}
              />
            )
            : isHtmlFile(data.path)
              ? <OwnerArtifactView key={shareToken} code={shareToken} metadata={data} />
              : <SharedFileView key={shareToken} code={shareToken} metadata={data} />}
        </Suspense>
      );
    case 'app':
      return <SharedAppView key={shareToken} code={shareToken} metadata={data} />;
    case 'drive':
      return <Navigate to={driveHref({ space: data.drive.space, file: data.drive.path, section: sectionOf(hash.slice(1)) })} replace />;
    case 'workspace':
      return <Navigate to={workspaceFilePath(data.workspace.id, data.workspace.path, hash.slice(1))} replace />;
    default:
      // A kind from a newer server than this tab: say so rather than crash.
      data satisfies never;
      return <ShareUnavailable variant="failed" onRetry={() => window.location.reload()} />;
  }
}
