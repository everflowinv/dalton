import React, { Suspense } from 'react';
import { useState } from 'react'; // DALTON-HOOK(monitors)
import { Download, FolderOpen, HardDrive } from 'lucide-react';
import { Code, Eye } from 'lucide-react'; // DALTON-HOOK(monitors)
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router';
import { isMarkdownFile } from '@/lib/dalton/sharedMarkdown'; // DALTON-HOOK(monitors)
import { SharedAskAgentAction } from '@/components/dalton/SharedAskAgentAction'; // DALTON-HOOK(shared-ask-agent)
import { SharedPageWithComments, type SharedPageRender } from '@/components/dalton/sharedComments/SharedPageWithComments'; // DALTON-HOOK(shared-file-comments)
import { withCopy } from '@/i18n';
import { driveHref } from '@/lib/driveLinks';
import { workspaceFilePath } from '../ChatAgent/utils/chatRoutes';
import { ShareTopBar, ShareTopBarAction } from './ShareTopBar';
import { SharedVersion } from './SharedVersion';
import { useShareInApp } from './shareInApp';
import { useSharedVersion } from './useSharedVersion';
import type { SharedPublicFileMetadata } from './api';

// Only in the app: a visitor has nowhere to save one.
const SaveCopyAction = React.lazy(withCopy(() => import('./SaveCopyAction'), ['drive']));

interface SharedPageViewProps {
  code: string;
  metadata: SharedPublicFileMetadata;
  /** Read the link again: the version on screen has stopped answering, or may have. */
  onStale: () => void;
}

/**
 * A file behind its `/a/` link, for anyone but its owner: the version that
 * was latest when the link was read, read only. No comments and no other
 * versions: those are the owner's. The page reads the link again when the
 * tab comes back and before the grant lapses; a new version then replaces
 * this one, and a stopped link takes the page away.
 */
export default function SharedPageView({ code, metadata, onStale }: SharedPageViewProps): React.ReactElement {
  const { t } = useTranslation();
  const navigate = useNavigate();
  // For a viewer who reaches the file itself, in the Drive or shared workspace it was published from.
  const { name, drive, workspace } = metadata;
  const label = metadata.title || name;
  const version = useSharedVersion(metadata, onStale);
  const { isHtml, download, downloading } = version;
  // DALTON-HOOK(monitors): a document shared with colleagues is not saved as a copy
  const copies = useShareInApp() && !drive && !workspace && metadata.copyable !== false;
  const isMarkdown = isMarkdownFile(metadata.path); // DALTON-HOOK(monitors)
  const [rawSource, setRawSource] = useState(false); // DALTON-HOOK(monitors)

  // DALTON-HOOK(shared-file-comments): drawn inside the comment shell where the viewer may comment
  const page: SharedPageRender = (tools, comments, onEntryChange) => (
    <div className="share-page">
      <ShareTopBar
        name={label}
        actions={( // DALTON-HOOK(shared-ask-agent)
          <>
            {drive && (
              <ShareTopBarAction
                icon={HardDrive}
                label={t('filePanel:linkMenu.openInDrive')}
                onClick={() => void navigate(driveHref({ space: drive.space, file: drive.path }))}
              />
            )}
            {workspace && (
              <ShareTopBarAction
                icon={FolderOpen}
                label={t('filePanel:linkMenu.openInWorkspace')}
                onClick={() => void navigate(workspaceFilePath(workspace.id, workspace.path))}
              />
            )}
            {copies && <Suspense fallback={null}><SaveCopyAction code={code} name={name} /></Suspense>}
            {tools}
            {/* DALTON-HOOK(monitors): View raw / View rendered toggle for Markdown files */}
            {!isHtml && isMarkdown && (
              <ShareTopBarAction icon={rawSource ? Eye : Code} label={rawSource ? t('filePanel:viewRendered') : t('filePanel:viewRaw')} onClick={() => setRawSource((v) => !v)} />
            )}
            {!isHtml && <ShareTopBarAction icon={Download} label={t('filePanel:download')} onClick={download} disabled={downloading} />}
            <SharedAskAgentAction kind="file" code={code} variant="topbar" /> {/* DALTON-HOOK(shared-ask-agent) */}
          </>
        )}
      />
      <SharedVersion
        code={code}
        metadata={metadata}
        version={version}
        title={label}
        onStale={onStale}
        rawSource={isMarkdown && rawSource}
        comments={comments}
        onEntryChange={onEntryChange}
      />
    </div>
  );
  // DALTON-HOOK(shared-file-comments)
  return (
    <SharedPageWithComments
      metadata={metadata}
      isHtml={isHtml}
      onEntry={!(isMarkdown && rawSource)}
      onStale={onStale}
      fallback={<div className="share-page"><ShareTopBar name={label} /></div>}
    >
      {page}
    </SharedPageWithComments>
  );
}
