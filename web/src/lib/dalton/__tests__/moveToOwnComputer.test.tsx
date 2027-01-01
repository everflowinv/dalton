import { act, renderHook, screen, within } from '@testing-library/react';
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

import { getComputerMoveNeeds, getComputerProviders, getComputers, moveComputer } from '@/pages/ChatAgent/utils/api';
import { useSshReadyFields } from '@/pages/ChatAgent/components/sshSetupState';
import { DAYTONA_ONLY, SECOND_ID, openDetails, openDialog, withSecond } from '@/pages/ChatAgent/components/__tests__/computersDialogHarness';
import type { SshReady } from '@/pages/ChatAgent/components/sshTarget';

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

  it('keeps the backup on for a new machine that takes Home', () => {
    const ready = { target: { host: '198.51.100.7', port: 22, username: 'me' }, probe: { suggested_root_dir: '/home/me/dalton', hostname: 'devbox', supported: true, problems: [] } } as unknown as SshReady;
    const { result } = renderHook(() => useSshReadyFields(ready, true));
    expect(result.current.create).toMatchObject({ files_backup: true });
    act(() => result.current.step.setRuntime({ runtime_profile: 'full', reuse_dependencies: false }));
    expect(result.current.create).toMatchObject({ files_backup: true });
  });
});
