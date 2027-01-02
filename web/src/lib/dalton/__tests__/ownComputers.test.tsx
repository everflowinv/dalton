import { act, renderHook, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { renderWithProviders } from '@/test/utils';
import type { SshReady } from '@/pages/ChatAgent/components/sshTarget';

const flags = vi.hoisted(() => ({ dalton: true }));
vi.mock('@/config/brand', async (importOriginal) => {
  const { daltonBuildMock } = await import('@/test/mocks/daltonAuth');
  return daltonBuildMock(importOriginal, () => flags.dalton);
});

vi.mock('@/pages/ChatAgent/utils/api', () => ({
  getComputerProviders: vi.fn(async () => ({ providers: [
    { kind: 'docker', is_default: true, allowed: null, default_name: 'Cloud computer' },
    { kind: 'ssh', is_default: false, allowed: null, default_name: 'SSH computer' },
  ] })),
  getComputers: vi.fn(async () => ({ computers: [], total: 0 })),
  getWorkspaceQuota: vi.fn(async () => ({ performance: null, max: null, always_on: null })),
  createSshPairing: vi.fn(async () => ({
    token: 't', command: 'pair', script_url: 'https://app.example.com/s', expires_at: '2099-01-01T00:00:00Z',
  })),
  getSshPairing: vi.fn(async () => ({ status: 'waiting', expires_at: '2099-01-01T00:00:00Z', machine: null, target: null, probe: null, error: null })),
  connectSshPairing: vi.fn(), probeSsh: vi.fn(), getSshKey: vi.fn(),
}));
vi.mock('@/hooks/useClaudeCode', () => ({ useClaudeCodeStatus: () => ({ enabled: false }) }));

import CreateComputerDialog from '@/pages/ChatAgent/components/CreateComputerDialog';
import { useSshReadyFields } from '@/pages/ChatAgent/components/sshSetupState';

const READY: SshReady = {
  target: { host: '198.51.100.7', port: 22, username: 'me' },
  probe: {
    host_key: 'ssh-ed25519 AAAAC3Nz', fingerprint: 'SHA256:abc123', os: 'linux', arch: 'x86_64',
    distro: 'Ubuntu 24.04', home: '/home/me', shell: '/bin/bash', is_root: false, has_sudo: true,
    disk_free_bytes: null, supported: true, problems: [], suggested_root_dir: '/home/me/langalpha',
    hostname: 'devbox', helper: false,
  },
};

/** The New computer dialog, on the page that connects a machine. */
async function openConnectPage() {
  renderWithProviders(<CreateComputerDialog onClose={() => {}} onSubmit={vi.fn()} busy={false} error={null} />);
  await userEvent.click(await screen.findByRole('radio', { name: flags.dalton ? /^Your own computer/ : /^Your machine \(SSH\)/ }));
  await screen.findByTestId('ssh-access-notice');
}

describe("a member's own computer in a Dalton build", () => {
  beforeEach(() => { flags.dalton = true; });

  it('keeps no copy of the workspace files on the server until the member asks for one', () => {
    const { result } = renderHook(() => useSshReadyFields(READY));
    expect(result.current.create).toMatchObject({ files_backup: false });
    act(() => result.current.step.setFilesBackup(true));
    expect(result.current.create).toMatchObject({ files_backup: true });
  });

  it('leaves the upstream default alone in other builds', () => {
    flags.dalton = false;
    const { result } = renderHook(() => useSshReadyFields(READY));
    expect(result.current.create).toMatchObject({ files_backup: true });
  });

  it('says what is different before the computer is connected', async () => {
    await openConnectPage();
    const notice = await screen.findByTestId('own-computer-notice');
    expect(notice).toBeVisible();
    expect(notice).toHaveTextContent('does not ask about each one');
  });

  it('shows no notice in other builds', async () => {
    flags.dalton = false;
    await openConnectPage();
    expect(screen.queryByTestId('own-computer-notice')).not.toBeInTheDocument();
  });
});
