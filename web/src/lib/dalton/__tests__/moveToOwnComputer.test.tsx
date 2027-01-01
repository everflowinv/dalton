import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest';

vi.mock('@/config/brand', async (importOriginal) => {
  const { daltonBuildMock } = await import('@/test/mocks/daltonAuth');
  return daltonBuildMock(importOriginal, () => true);
});
vi.mock('@/pages/ChatAgent/utils/api', async () => ({
  ...(await import('@/pages/ChatAgent/components/__tests__/computersDialogApi').then((m) => m.computersApi())),
  getComputerMove: vi.fn(async () => null),
  getComputerMoveNeeds: vi.fn(),
  moveComputer: vi.fn(),
  goOnWithComputerMove: vi.fn(),
  cancelComputerMove: vi.fn(),
}));

import {
  createComputer, createSshPairing, getComputerMoveNeeds, getComputerProviders, getComputers, getSshPairing, moveComputer,
} from '@/pages/ChatAgent/utils/api';
import { DAYTONA_ONLY, SECOND_ID, openDetails, openDialog, withSecond } from '@/pages/ChatAgent/components/__tests__/computersDialogHarness';

/** From a computer's menu to where it moves, with the second computer as `patch` has it. */
async function openMove(patch: Record<string, unknown>) {
  (getComputers as Mock).mockResolvedValue(withSecond({ status: 'running', provider_ref: 'ref', files_backup: true, ...patch }));
  const user = userEvent.setup();
  openDialog();
  const menu = await openDetails(user, 'Alpha Research', 'Manage computer');
  await user.click(within(menu!).getByRole('menuitem', { name: /^Move to another computer/ }));
  const dialog = await screen.findByRole('dialog', { name: 'Move Alpha Research' });
  const go = await within(dialog).findByRole('button', { name: 'Continue' });
  return { user, dialog, go };
}

beforeEach(() => {
  vi.clearAllMocks();
  (getComputerProviders as Mock).mockResolvedValue({ providers: DAYTONA_ONLY, tunnels: false });
  (getComputerMoveNeeds as Mock).mockResolvedValue({ new_bytes: 1, beside_bytes: 1 });
  (moveComputer as Mock).mockReturnValue(new Promise(() => {}));
});

describe('moving a whole computer in a Dalton build', () => {
  it("says what stays on the server before it goes to the member's own machine", async () => {
    const { user, dialog, go } = await openMove({ kind: 'ssh', root_dir: '/home/me' });
    await user.click(await within(dialog).findByRole('button', { name: /Second machine|Move to/ }));
    await user.click(await screen.findByRole('option', { name: /Second machine/ }));
    // In the same render as the pick, so there is no Continue without it.
    expect(within(dialog).getByTestId('move-to-own-computer-notice')).toHaveTextContent(/stays there after the move.*stop being shared/);
    await user.click(go);
    expect((moveComputer as Mock).mock.calls[0][1]).toEqual({ computer_id: SECOND_ID });
  });

  it('says nothing of it between cloud computers', async () => {
    const { user, dialog } = await openMove({});
    await user.click(await within(dialog).findByRole('button', { name: /Second machine|Move to/ }));
    await user.click(await screen.findByRole('option', { name: /Second machine/ }));
    expect(within(dialog).queryByTestId('move-to-own-computer-notice')).toBeNull();
  });

  it('adds a new machine of their own with its backup on, then moves Home there', async () => {
    (getComputerProviders as Mock).mockResolvedValue({
      providers: [...DAYTONA_ONLY, { kind: 'ssh', is_default: false, allowed: null, default_name: 'SSH computer' }], tunnels: false,
    });
    const target = { host: '198.51.100.7', port: 22, username: 'me' };
    (createSshPairing as Mock).mockResolvedValue({
      token: 't', command: 'pair', script_url: 'https://app.example.com/s', expires_at: '2099-01-01T00:00:00Z',
    });
    (getSshPairing as Mock).mockResolvedValue({
      status: 'ready', expires_at: '2099-01-01T00:00:00Z', machine: null, target, error: null,
      probe: {
        host_key: 'ssh-ed25519 AAAAC3Nz', fingerprint: 'SHA256:abc123', os: 'linux', arch: 'x86_64',
        distro: 'Ubuntu 24.04', home: '/home/me', shell: '/bin/bash', is_root: false, has_sudo: true,
        disk_free_bytes: null, supported: true, problems: [], suggested_root_dir: '/home/me/dalton',
        hostname: 'devbox', helper: false,
      },
    });
    const { user, dialog, go } = await openMove({ status: 'deleted' });
    await within(dialog).findByRole('button', { name: /New computer/ });
    await user.click(go);
    // The only kind a cloud computer's move can make here, so there is nothing to pick.
    expect(await screen.findByRole('checkbox', { name: 'Back up workspace files' })).toBeChecked();

    const added = withSecond({ kind: 'ssh', name: 'devbox', status: 'running', provider_ref: 'ref', files_backup: true, root_dir: '/home/me/dalton' });
    (createComputer as Mock).mockImplementation(async () => {
      (getComputers as Mock).mockResolvedValue(added);
      return added.computers[1];
    });
    await user.click(screen.getByRole('button', { name: 'Add computer' }));
    expect((createComputer as Mock).mock.calls[0][0]).toMatchObject({ files_backup: true });

    expect(await screen.findByTestId('move-to-own-computer-notice')).toBeVisible();
    await user.click(await screen.findByRole('button', { name: 'Continue' }));
    expect((moveComputer as Mock).mock.calls[0][1]).toEqual({ computer_id: SECOND_ID });
  });
});
