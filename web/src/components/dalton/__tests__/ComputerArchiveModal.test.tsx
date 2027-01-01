import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { Mock } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { renderWithProviders } from '@/test/utils';
import type { ArchivePreviewResponse } from '@/pages/ChatAgent/utils/api';

vi.mock('@/config/hostMode', () => ({
  HOST_MODE: 'platform',
  isPlatformMode: true,
  APP_ENTRY_PATH: '/app',
}));

vi.mock('@/components/ui/use-toast', () => ({ toast: vi.fn() }));
vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: null, isLoading: false, isError: false }) }));

const mockGetComputerArchivePreview = vi.fn<(computerId: string) => Promise<ArchivePreviewResponse>>();
const mockArchiveComputerWithSnapshot = vi.fn();

vi.mock('@/lib/dalton/computerArchiveApi', () => ({
  getComputerArchivePreview: (computerId: string) => mockGetComputerArchivePreview(computerId),
  archiveComputerWithSnapshot: (...args: unknown[]) => mockArchiveComputerWithSnapshot(...args),
}));

vi.mock('@/pages/ChatAgent/utils/api', () =>
  import('@/pages/ChatAgent/components/__tests__/computersDialogApi').then((m) => m.computersApi()),
);

import {
  getComputerProviders,
  getComputers,
  getComputerStorage,
  getWorkspace,
  getWorkspaces,
} from '@/pages/ChatAgent/utils/api';
import {
  DAYTONA_ONLY,
  LIVE_LIST,
  SECOND_ID,
  withSecond,
  openDialog,
} from '@/pages/ChatAgent/components/__tests__/computersDialogHarness';
import ComputerArchiveModal from '@/components/dalton/ComputerArchiveModal';

const mockGetComputers = getComputers as Mock;
const mockProviders = getComputerProviders as Mock;
const mockStorage = getComputerStorage as Mock;
const mockWorkspaces = getWorkspaces as Mock;
const mockGetWorkspace = getWorkspace as Mock;

function makeSnapshot(names: string[]): ArchivePreviewResponse {
  return {
    computer_id: SECOND_ID,
    computer_name: 'Second machine',
    computer_kind: 'daytona',
    computer_status: 'stopped',
    archivable: true,
    expected_workspaces: names.map((name, i) => ({
      workspace_id: `ws-${i + 1}`,
      name,
      dir_name: name,
      status: 'stopped',
      is_stand_in: false,
    })),
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  mockGetComputers.mockResolvedValue(LIVE_LIST);
  mockProviders.mockResolvedValue({ providers: DAYTONA_ONLY });
  mockStorage.mockResolvedValue({ live: true, disk: null, workspaces: [], other_bytes: 0 });
  mockWorkspaces.mockResolvedValue({ workspaces: [], total: 0 });
  mockGetWorkspace.mockResolvedValue({ workspace_id: 'ws-1', computer_id: SECOND_ID });
});

describe('ComputerArchiveModal and ComputersDialog integration', () => {
  it('mounts archive modal as a sibling, covers parent ComputersDialog, and submits snapshot', async () => {
    const user = userEvent.setup();
    const snapshot = makeSnapshot(['NVDA', 'AAPL']);
    mockGetComputers.mockResolvedValue(withSecond({ kind: 'daytona', status: 'stopped', provider_ref: 'disk' }));
    mockGetComputerArchivePreview.mockResolvedValueOnce(snapshot);
    mockArchiveComputerWithSnapshot.mockResolvedValueOnce({
      computer_id: SECOND_ID,
      status: 'stopped',
      message: 'Archived',
    });

    openDialog({ view: 'details', computerId: SECOND_ID });
    await user.click(await screen.findByRole('button', { name: 'Manage computer' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Archive' }));

    const archiveDialog = await screen.findByRole('dialog', { name: /confirm computer archive/i });
    expect(await within(archiveDialog).findByText('NVDA')).toBeInTheDocument();
    // Parent dialog is covered (hidden from the accessibility tree while stacked archive dialog is open).
    expect(screen.getAllByRole('dialog')).toHaveLength(1);

    await user.click(within(archiveDialog).getByRole('button', { name: /confirm archive/i }));
    await waitFor(() =>
      expect(mockArchiveComputerWithSnapshot).toHaveBeenCalledWith(SECOND_ID, {
        expected_computer_id: SECOND_ID,
        expected_workspaces: snapshot.expected_workspaces,
      }),
    );
  });

  it('invalidates stale snapshot on 409 scope_changed, disables confirm when reload fails, and lets retry recover', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const initialSnapshot = makeSnapshot(['NVDA']);
    const freshSnapshot = makeSnapshot(['NVDA', 'MSFT']);

    mockGetComputerArchivePreview
      .mockResolvedValueOnce(initialSnapshot)
      .mockRejectedValueOnce(new Error('network down'))
      .mockResolvedValueOnce(freshSnapshot);

    mockArchiveComputerWithSnapshot
      .mockRejectedValueOnce({
        response: {
          status: 409,
          data: { detail: { code: 'scope_changed' } },
        },
      })
      .mockResolvedValueOnce({
        computer_id: SECOND_ID,
        status: 'stopped',
        message: 'Archived',
      });

    renderWithProviders(<ComputerArchiveModal computerId={SECOND_ID} onClose={onClose} />);
    const dialog = await screen.findByRole('dialog', { name: /confirm computer archive/i });
    expect(await within(dialog).findByText('NVDA')).toBeInTheDocument();

    await user.click(within(dialog).getByRole('button', { name: /confirm archive/i }));

    // Reload fails after 409: stale snapshot must be gone, confirm stays disabled, and retry button appears.
    const retryBtn = await within(dialog).findByRole('button', { name: 'Retry' });
    expect(within(dialog).queryByText('NVDA')).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: /confirm archive/i })).toBeDisabled();

    await user.click(retryBtn);
    expect(await within(dialog).findByText('MSFT')).toBeInTheDocument();
    const confirmBtn = within(dialog).getByRole('button', { name: /confirm archive/i });
    expect(confirmBtn).toBeEnabled();

    await user.click(confirmBtn);
    await waitFor(() =>
      expect(mockArchiveComputerWithSnapshot).toHaveBeenLastCalledWith(SECOND_ID, {
        expected_computer_id: SECOND_ID,
        expected_workspaces: freshSnapshot.expected_workspaces,
      }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('renders expand button with tap-target when more than 5 workspaces exist', async () => {
    const user = userEvent.setup();
    mockGetComputerArchivePreview.mockResolvedValueOnce(
      makeSnapshot(['WS-1', 'WS-2', 'WS-3', 'WS-4', 'WS-5', 'WS-6']),
    );

    renderWithProviders(<ComputerArchiveModal computerId={SECOND_ID} onClose={vi.fn()} />);
    const dialog = await screen.findByRole('dialog', { name: /confirm computer archive/i });
    const expandBtn = await within(dialog).findByRole('button', { name: /show all 6 workspaces/i });
    expect(expandBtn).toHaveClass('tap-target');
    expect(within(dialog).queryByText('WS-6')).not.toBeInTheDocument();

    await user.click(expandBtn);
    expect(within(dialog).getByText('WS-6')).toBeInTheDocument();
  });

  it('clears the previous snapshot and disables confirm if a re-triggered load fails', async () => {
    const user = userEvent.setup();
    mockGetComputerArchivePreview
      .mockResolvedValueOnce(makeSnapshot(['NVDA']))
      .mockRejectedValueOnce(new Error('reload failed'))
      .mockResolvedValueOnce(makeSnapshot(['AMD']));

    const { rerender } = renderWithProviders(
      <ComputerArchiveModal computerId={SECOND_ID} onClose={vi.fn()} />,
    );
    const dialog = await screen.findByRole('dialog', { name: /confirm computer archive/i });
    expect(await within(dialog).findByText('NVDA')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: /confirm archive/i })).toBeEnabled();

    rerender(<ComputerArchiveModal computerId="comp-other" onClose={vi.fn()} />);

    const retryBtn = await within(dialog).findByRole('button', { name: 'Retry' });
    expect(within(dialog).queryByText('NVDA')).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: /confirm archive/i })).toBeDisabled();

    await user.click(retryBtn);
    expect(await within(dialog).findByText('AMD')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: /confirm archive/i })).toBeEnabled();
  });

  it('shows the whole-computer power notice when opened from a workspace', async () => {
    openDialog({
      view: 'details',
      computerId: SECOND_ID,
      returnTo: { workspaceId: 'ws-1', name: 'Research' },
    });

    const dialog = await screen.findByRole('dialog', { name: 'Computer settings' });
    expect(
      within(dialog).getByText(
        'Your workspaces are folders on these machines. Starting or stopping one affects every workspace it holds.',
      ),
    ).toBeInTheDocument();
  });
});
