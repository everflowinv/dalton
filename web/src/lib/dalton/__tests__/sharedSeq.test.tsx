/** The version badge says what people with access see, whichever way the file is shared. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import type { Artifact } from '@/types/api';

vi.mock('@/pages/Monitors/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/pages/Monitors/api')>()),
  getMonitorByArtifact: vi.fn(),
  getSharedDocumentByArtifact: vi.fn(),
}));

import { getMonitorByArtifact, getSharedDocumentByArtifact } from '@/pages/Monitors/api';
import { useDaltonSharedSeq } from '../headerUnshare';

const monitor = getMonitorByArtifact as Mock;
const doc = getSharedDocumentByArtifact as Mock;
const record = { artifact_id: 'art-1', path: 'results/report.html', shared: false, latest_seq: 3 } as Artifact;

function Seq({ of }: { of: Artifact }) {
  return <output>{useDaltonSharedSeq(of)}</output>;
}

describe('useDaltonSharedSeq', () => {
  beforeEach(() => {
    monitor.mockReset().mockResolvedValue(null);
    doc.mockReset().mockResolvedValue(null);
  });

  it('follows a regular share, ahead of the dashboard row it replaced', async () => {
    doc.mockResolvedValue({ visibility: 'company', published_seq: 2 });
    monitor.mockResolvedValue({ visibility: 'own', published_seq: 1 });
    renderWithProviders(<Seq of={record} />);
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('2'));
  });

  it('follows a dashboard colleagues can open', async () => {
    monitor.mockResolvedValue({ visibility: 'members', published_seq: 3 });
    renderWithProviders(<Seq of={record} />);
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('3'));
  });

  it('is 0 once sharing stopped', async () => {
    doc.mockResolvedValue({ visibility: 'own', published_seq: 2 });
    renderWithProviders(<Seq of={record} />);
    await waitFor(() => expect(doc).toHaveBeenCalled());
    expect(screen.getByRole('status')).toHaveTextContent('0');
  });

  it("reads the link's own version without asking", () => {
    renderWithProviders(<Seq of={{ ...record, shared: true, shared_seq: 1 } as Artifact} />);
    expect(screen.getByRole('status')).toHaveTextContent('1');
    expect(doc).not.toHaveBeenCalled();
  });
});
