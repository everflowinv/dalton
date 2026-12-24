import React from 'react';
import { CommentTools } from '@/pages/ChatAgent/components/viewers/html/comments/CommentTools';
import { FileBotChip } from '@/pages/ChatAgent/components/filePanel/FileBotChip';
import type { CommentUi } from '@/pages/ChatAgent/components/viewers/html/comments/useCommentUi';
import type { HtmlFrameDocState } from '@/pages/ChatAgent/components/viewers/html/pageProtocol';

export interface ResolveFileCrumbToolsInput {
  isMobile: boolean;
  viewer: string | null;
  isEditing: boolean;
  htmlDocState: HtmlFrameDocState | null;
  hasCommentsPath: boolean;
  comments: CommentUi | null | undefined;
  tabId: string;
  workspaceId: string;
  modeDisabled: boolean;
  defaultArtifact: React.ReactNode;
  defaultTools: React.ReactNode;
}

export interface FileCrumbControls {
  artifact: React.ReactNode;
  tools: React.ReactNode;
}

/**
 * Pick the crumb-row artifact controls and comment tools for an open file:
 * - Hide both on mobile non-editing HTML views (folded into the mobile overflow
 *   menu) and on unbridged HTML documents.
 * - On a linked HTML document (iframe navigated to a workspace-linked page),
 *   hide the opened file's artifact controls and bind `CommentTools` to the
 *   linked page's path.
 * - Fall back to upstream's defaults otherwise.
 */
export function resolveFileCrumbControls({
  isMobile,
  viewer,
  isEditing,
  htmlDocState,
  hasCommentsPath,
  comments,
  tabId,
  workspaceId,
  modeDisabled,
  defaultArtifact,
  defaultTools,
}: ResolveFileCrumbToolsInput): FileCrumbControls {
  if ((isMobile && viewer === 'html' && !isEditing) || htmlDocState?.kind === 'unbridged') {
    return { artifact: null, tools: null };
  }
  if (htmlDocState?.kind === 'linked') {
    const tools = hasCommentsPath && comments ? (
      <>
        <FileBotChip workspaceId={workspaceId} path={htmlDocState.path} />
        <CommentTools
          tabId={tabId}
          workspaceId={workspaceId}
          target={{ kind: 'file', path: htmlDocState.path }}
          ui={comments}
          variant="crumb"
          modeDisabled={modeDisabled}
        />
      </>
    ) : defaultTools;
    return { artifact: null, tools };
  }
  return { artifact: defaultArtifact, tools: defaultTools };
}
