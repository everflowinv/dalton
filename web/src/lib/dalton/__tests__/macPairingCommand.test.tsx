/** A Mac takes the SSH command, not the helper's, so this deployment opens on it there. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { renderWithProviders } from '@/test/utils';

vi.mock('@/config/brand', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/brand')>()),
  isDaltonBuild: true,
}));
vi.mock('@/pages/ChatAgent/utils/api', () => ({
  getComputerProviders: vi.fn(async () => ({
    tunnels: true, windows: true,
    providers: [
      { kind: 'docker', is_default: true, allowed: null, default_name: 'Cloud computer' },
      { kind: 'ssh', is_default: false, allowed: null, default_name: 'SSH computer' },
    ],
  })),
  getComputers: vi.fn(async () => ({ computers: [] })),
  getWorkspaceQuota: vi.fn(async () => ({ performance: null, max: null, always_on: null })),
  createSshPairing: vi.fn(),
  getSshPairing: vi.fn(),
  connectSshPairing: vi.fn(),
  probeSsh: vi.fn(),
  getSshKey: vi.fn(),
}));

import { createSshPairing, getSshPairing } from '@/pages/ChatAgent/utils/api';
import CreateComputerDialog from '@/pages/ChatAgent/components/CreateComputerDialog';

async function openOn(platform: string) {
  vi.spyOn(navigator, 'platform', 'get').mockReturnValue(platform);
  const user = userEvent.setup();
  renderWithProviders(<CreateComputerDialog onClose={() => {}} onSubmit={vi.fn()} busy={false} error={null} />);
  await user.click(await screen.findByRole('radio', { name: /^Your own computer/ }));
  return user;
}

beforeEach(() => {
  (createSshPairing as Mock).mockResolvedValue({
    token: 'tok1', command: 'ssh-command', script_url: 'https://app.example.com/tok1/script',
    expires_at: '2026-10-18T12:15:00Z', linux_helper_pairing_code: 'abcd1234',
    linux_helper_command: 'install-helper', cli_command: 'npx-command', windows_command: 'windows-command',
  });
  (getSshPairing as Mock).mockResolvedValue({
    status: 'waiting', expires_at: '2026-10-18T12:15:00Z', machine: null, target: null, probe: null, error: null,
  });
});

describe('the command a new computer starts on', () => {
  it('is the SSH one on a Mac, with Remote Login named first, and the helper one a click away', async () => {
    const user = await openOn('MacIntel');
    expect(await screen.findByText('ssh-command')).toBeVisible();
    expect(await screen.findByTestId('mac-command-hint')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Use the helper instead' }));
    expect(screen.getByText('npx-command')).toBeVisible();
  });

  it('is the helper one elsewhere, which says where the command for a Mac is', async () => {
    const user = await openOn('Linux x86_64');
    expect(await screen.findByText('npx-command')).toBeVisible();
    expect(await screen.findByTestId('mac-command-hint')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Use SSH instead' }));
    expect(await screen.findByText('ssh-command')).toBeVisible();
  });
});

describe('the cards a new computer is picked from', () => {
  it.each(['Win32', 'MacIntel', 'Linux x86_64'])('are the cloud one and one for any computer of your own, on %s', async (platform) => {
    await openOn(platform);
    expect(screen.getAllByRole('radio')).toHaveLength(2);
    expect(screen.getByRole('radio', { name: /^Cloud computer/ })).toBeVisible();
  });

  it('opens on the PowerShell command on a PC', async () => {
    await openOn('Win32');
    expect(await screen.findByText('windows-command')).toBeVisible();
  });
});

describe('what a machine lacks', () => {
  it('says a missing Node in plain words and leaves the rest as the server words it', async () => {
    const { ComputerProblemSlot } = await import('../OwnComputerNoticeSlot');
    renderWithProviders(
      <>
        <ComputerProblemSlot text="Node is not installed for the agent's Everflow command line; everything else works." />
        <ComputerProblemSlot text="Node v18.20.4 is too old for the agent's Everflow command line." />
      </>,
    );
    await waitFor(() => expect(screen.queryByText(/is not installed for the agent/)).toBeNull());
    expect(screen.getByText(/v18\.20\.4 is too old/)).toBeVisible();
  });
});
