/**
 * Pure entry-file capability checks for shared-file comments. Kept separate
 * from `sharedFileCommentsApi.ts` so `SharedPageView` does not pull the API,
 * cache, or request-key code into the initial bundle.
 */
import { bodyMode } from '@/pages/ChatAgent/components/filePanel/fileBody';
import { getFileExtension, viewerFor } from '@/pages/ChatAgent/components/filePanel/fileMeta';
import { commentViewer } from '@/pages/ChatAgent/components/viewers/comments/commentViewer';

/** Excel workbooks support grid comments, without sending to the agent. */
export function isExcelPath(path: string): boolean {
  const ext = getFileExtension(path);
  return ext === 'xlsx' || ext === 'xlsm' || ext === 'xls';
}

/** Whether a shared file's entry viewer supports the comment layer. */
export function sharedFileSupportsComments(path: string): boolean {
  const mode = bodyMode(path);
  if (mode === 'none') return false;
  if (mode === 'html' || mode === 'image' || mode === 'buffer') return true;
  return commentViewer(viewerFor(path, null), true) !== null;
}
