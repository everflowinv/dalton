import { api } from '@/api/client';
import type { ComputerActionResponse } from '@/types/api';
import { COMPUTER_MUTATION_TIMEOUT_MS } from '@/pages/ChatAgent/utils/api/computers';
import type {
  ArchivePreviewResponse,
  ArchiveWorkspaceSnapshotItem,
} from '@/pages/ChatAgent/utils/api/workspaces';

export async function getComputerArchivePreview(computerId: string): Promise<ArchivePreviewResponse> {
  if (!computerId) throw new Error('Computer ID is required');
  const { data } = await api.get<ArchivePreviewResponse>(
    `/api/v1/computers/${computerId}/archive-preview`,
    { timeout: COMPUTER_MUTATION_TIMEOUT_MS },
  );
  return data;
}

export async function archiveComputerWithSnapshot(
  computerId: string,
  snapshot: {
    expected_computer_id: string;
    expected_workspaces: ArchiveWorkspaceSnapshotItem[];
  },
): Promise<ComputerActionResponse> {
  if (!computerId) throw new Error('Computer ID is required');
  const { data } = await api.post<ComputerActionResponse>(
    `/api/v1/computers/${computerId}/archive`,
    snapshot,
    { timeout: COMPUTER_MUTATION_TIMEOUT_MS },
  );
  return data;
}
