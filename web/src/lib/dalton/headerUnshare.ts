import { useContext } from 'react';
import { QueryClient, QueryClientContext, useQuery } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import {
  getMonitorByArtifact,
  getSharedDocumentByArtifact,
  type MonitorSummary,
  type SharedDocumentSummary,
} from '@/pages/Monitors/api';
import { isHtmlFile } from '@/pages/ChatAgent/utils/filePaths';
import { sharedSeq, useArtifactRecord } from '@/hooks/useArtifact';
import type { Artifact } from '@/types/api';
import { targetFor as artifactTargetFor } from '@/lib/artifactTarget';

const FALLBACK_HEADER_UNSHARE_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

/**
 * File-header stop-share entry: the path it acts on (owners act on the bound
 * artifact document) and whether it should show — an active link, a public
 * dashboard monitor, or a shared document (`members` / `company` / `public`,
 * including HTML shared without dashboard mode).
 */
export function useDaltonHeaderUnshare({
  workspaceId,
  accessKind,
  artifactDoc,
  selectedFile,
  root,
  openUnshareOnly,
}: {
  workspaceId: string;
  accessKind: string;
  artifactDoc: string | null | undefined;
  selectedFile: string | null | undefined;
  root: string | null | undefined;
  openUnshareOnly: boolean;
}): { unsharePath: string | null | undefined; unshareShared: boolean } {
  const unsharePath = accessKind === 'owner' && artifactDoc ? artifactDoc : selectedFile;
  const { data: record } = useArtifactRecord(
    openUnshareOnly ? workspaceId : null,
    openUnshareOnly && unsharePath ? artifactTargetFor('file', unsharePath, root) : null,
  );
  const unshareShared = useDaltonHeaderUnshareShared(record, unsharePath, accessKind, openUnshareOnly);
  return { unsharePath, unshareShared };
}

/**
 * Effective Dalton share check (`document row ?? monitor row`):
 * a shared document row is active when visibility is not `own`; otherwise
 * an HTML monitor row is active for stop-share when visibility is `public`.
 */
export function hasActiveDaltonShare({
  isHtml,
  monitor,
  sharedDoc,
}: {
  isHtml: boolean;
  monitor: Pick<MonitorSummary, 'visibility'> | null | undefined;
  sharedDoc: Pick<SharedDocumentSummary, 'visibility'> | null | undefined;
}): boolean {
  return sharedDoc
    ? sharedDoc.visibility !== 'own'
    : Boolean(isHtml && monitor?.visibility === 'public');
}

export function useDaltonArtifactUnshareVisible({
  artifactId,
  isHtml,
  isArtifactShared,
}: {
  artifactId: string;
  isHtml: boolean;
  isArtifactShared: boolean;
}): boolean {
  const { data: monitor } = useQuery<MonitorSummary | null>({
    queryKey: queryKeys.daltonMonitors.byArtifact(artifactId),
    queryFn: () => getMonitorByArtifact(artifactId),
    enabled: Boolean(artifactId && isHtml),
    staleTime: 30_000,
    retry: false,
  });
  const { data: sharedDoc } = useQuery<SharedDocumentSummary | null>({
    queryKey: queryKeys.daltonMonitors.sharedDocumentByArtifact(artifactId),
    queryFn: () => getSharedDocumentByArtifact(artifactId),
    enabled: Boolean(artifactId),
    staleTime: 30_000,
    retry: false,
  });
  return isArtifactShared || hasActiveDaltonShare({ isHtml, monitor, sharedDoc });
}

function useDaltonHeaderUnshareShared(
  record: { artifact_id?: string | null; shared?: boolean | null } | null | undefined,
  filePath: string | null | undefined,
  accessKind: string,
  openUnshareOnly: boolean,
): boolean {
  const contextClient = useContext(QueryClientContext);
  const queryClient = contextClient ?? FALLBACK_HEADER_UNSHARE_QUERY_CLIENT;
  const enabled = Boolean(contextClient && openUnshareOnly);
  const isHtml = Boolean(filePath && isHtmlFile(filePath));
  const id = record?.artifact_id ?? '';
  const recordShared = Boolean(record?.shared);

  const { data: monitor } = useQuery<MonitorSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.byArtifact(id),
      queryFn: () => getMonitorByArtifact(id),
      enabled: Boolean(enabled && id && isHtml),
      retry: false,
    },
    queryClient,
  );

  const { data: sharedDoc } = useQuery<SharedDocumentSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.sharedDocumentByArtifact(id),
      queryFn: () => getSharedDocumentByArtifact(id),
      enabled: Boolean(enabled && id),
      retry: false,
    },
    queryClient,
  );

  // Effective share follows document row ?? monitor row.
  const activeDaltonShare = hasActiveDaltonShare({ isHtml, monitor, sharedDoc });

  return accessKind === 'owner'
    ? !recordShared && activeDaltonShare
    : Boolean(recordShared || activeDaltonShare);
}

/**
 * The version people with access see, 0 when the file is not shared: the
 * upstream link's, else the regular share's or the dashboard's. Dalton's
 * shares never set the link's own `shared`.
 */
export function useDaltonSharedSeq(record: Artifact | null | undefined): number {
  const contextClient = useContext(QueryClientContext);
  const queryClient = contextClient ?? FALLBACK_HEADER_UNSHARE_QUERY_CLIENT;
  const id = record?.artifact_id ?? '';
  const enabled = Boolean(contextClient && id && !record?.shared && (record?.latest_seq ?? 0) > 0);

  const { data: sharedDoc } = useQuery<SharedDocumentSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.sharedDocumentByArtifact(id),
      queryFn: () => getSharedDocumentByArtifact(id),
      enabled,
      staleTime: 30_000,
      retry: false,
    },
    queryClient,
  );
  const { data: monitor } = useQuery<MonitorSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.byArtifact(id),
      queryFn: () => getMonitorByArtifact(id),
      enabled: enabled && isHtmlFile(record?.path ?? ''),
      staleTime: 30_000,
      retry: false,
    },
    queryClient,
  );

  if (record?.shared) return sharedSeq(record);
  const active = sharedDoc ?? monitor;
  return enabled && active && active.visibility !== 'own' ? active.published_seq : 0;
}

/**
 * True when the share dialog should show the "Stop sharing" action:
 * active upstream link, active shared document (`members`/`company`/`public`),
 * or public dashboard monitor (effective share follows document row ?? monitor row).
 */
export function canStopDaltonShare({
  shared,
  activeShare,
  existingSharedDoc,
}: {
  shared: boolean;
  activeShare: Pick<MonitorSummary | SharedDocumentSummary, 'visibility'> | null;
  existingSharedDoc: Pick<SharedDocumentSummary, 'visibility'> | null;
}): boolean {
  return shared || hasActiveDaltonShare({ isHtml: true, monitor: activeShare, sharedDoc: existingSharedDoc });
}
