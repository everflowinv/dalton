/**
 * Keeps `SharedPageView` thin: checks whether colleague comments apply to this
 * file, tracks whether the viewer is still on the entry file, and lazily loads
 * `SharedFileCommentsShell` only when `metadata.can_comment === true`.
 */
import React, { Suspense, useState, type ReactNode } from 'react';
import { withCopy } from '@/i18n';
import { lazyWithMotion } from '@/lib/lazyWithMotion';
import type { ViewerCommentsTarget } from '@/pages/ChatAgent/components/viewers/comments/ViewerComments';
import type { SharedPublicFileMetadata } from '@/pages/SharedChat/api';
import { sharedFileSupportsComments } from './sharedFileCommentSupport';

const SharedFileCommentsShell = lazyWithMotion(
  withCopy(() => import('./SharedFileCommentsShell'), ['chatView', 'computers', 'dalton', 'models', 'pageViewer', 'workspaces']),
);

export type SharedPageRender = (
  tools: ReactNode,
  comments: ViewerCommentsTarget | null,
  onEntryChange: ((onEntry: boolean) => void) | undefined,
) => ReactNode;

export interface SharedPageWithCommentsProps {
  metadata: SharedPublicFileMetadata;
  isHtml: boolean;
  /** False while the page itself shows something other than the entry file, as its raw source. */
  onEntry: boolean;
  onStale: () => void;
  fallback: ReactNode;
  children: SharedPageRender;
}

export function SharedPageWithComments({
  metadata,
  isHtml,
  onEntry,
  onStale,
  fallback,
  children,
}: SharedPageWithCommentsProps): React.ReactElement {
  const [entryOk, setEntryOk] = useState(true);
  const canComment = metadata.can_comment === true && sharedFileSupportsComments(metadata.path);

  if (!canComment) return <>{children(null, null, undefined)}</>;
  return (
    <Suspense fallback={fallback}>
      <SharedFileCommentsShell metadata={metadata} isHtml={isHtml} onEntry={onEntry && entryOk} onStale={onStale}>
        {(tools, comments) => children(tools, comments, setEntryOk)}
      </SharedFileCommentsShell>
    </Suspense>
  );
}
