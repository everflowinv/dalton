/**
 * Thin `BridgedFrame` integration for colleague comments on a shared HTML page.
 */
import { Suspense, useCallback, useMemo, type ReactNode } from 'react';
import { artifactPathKey } from '@/hooks/useArtifact';
import type { ViewerCommentsTarget } from '@/pages/ChatAgent/components/viewers/comments/ViewerComments';
import type { HtmlFrameDocState } from '@/pages/ChatAgent/components/viewers/html/BridgedFrame';
import { LazyCommentLayer } from '@/pages/ChatAgent/components/viewers/html/comments/lazyCommentLayer';
import type { FrameView } from '@/pages/ChatAgent/components/viewers/html/BridgedFrame';
import type { PageBridge } from '@/pages/ChatAgent/components/viewers/html/usePageBridge';

export interface SharedHtmlCommentFrameProps {
  expectedDocKey?: string | null;
  onDocStateChange?: (state: HtmlFrameDocState, frameKey: string | null) => void;
  overlay?: (bridge: PageBridge, view: FrameView) => ReactNode;
}

export function useSharedHtmlComments(
  path: string,
  comments: ViewerCommentsTarget | null,
  onEntryChange?: (onEntry: boolean) => void,
): SharedHtmlCommentFrameProps {
  const expectedDocKey = useMemo(() => artifactPathKey(path, null), [path]);
  const onDocStateChange = useCallback(
    (state: HtmlFrameDocState) => {
      if (state.kind === 'linked' || state.kind === 'unbridged') onEntryChange?.(false);
      else if (state.kind === 'current' || state.kind === 'bridged_root') onEntryChange?.(true);
    },
    [onEntryChange],
  );

  return useMemo<SharedHtmlCommentFrameProps>(
    () => ({
      expectedDocKey: onEntryChange ? expectedDocKey : null,
      onDocStateChange: onEntryChange ? onDocStateChange : undefined,
      overlay: comments
        ? (bridge, view) => (
            <Suspense fallback={null}>
              <LazyCommentLayer
                tabId={comments.tabId}
                workspaceId={comments.workspaceId}
                target={comments}
                bridge={bridge}
                view={view}
                active={comments.active}
                ui={comments.ui}
              />
            </Suspense>
          )
        : undefined,
    }),
    [comments, expectedDocKey, onDocStateChange, onEntryChange],
  );
}
