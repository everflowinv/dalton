/** The file panel says where a workspace's files are on the member's own computer. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { renderWithProviders } from '@/test/utils';

vi.mock('@/config/brand', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/brand')>()),
  isDaltonBuild: true,
}));
vi.mock('@/config/publicConfig', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/publicConfig')>()),
  getDaltonPublicConfig: () => ({ windows_environment: 'My-Desk' }),
}));
vi.mock('@/hooks/useWorkspace', () => ({
  useWorkspace: () => ({ data: { status: 'running', name: 'ws', computer_id: 'c1', dir_name: '研究' } }),
}));
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'dark' }) }));
const machine = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
vi.mock('@/pages/ChatAgent/hooks/useComputers', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/pages/ChatAgent/hooks/useComputers')>()),
  useComputer: () => ({ data: machine.current }),
}));
const copyText = vi.hoisted(() => vi.fn(async () => {}));
vi.mock('@/lib/clipboard', async (importOriginal) => ({ ...(await importOriginal<typeof import('@/lib/clipboard')>()), copyText }));

import FilePanel from '@/pages/ChatAgent/components/FilePanel';
import { workspaceFolder } from '../WorkspaceFolder';

const PC = {
  computer_id: 'c1', kind: 'ssh', name: 'PC', status: 'running', root_dir: '/home/agent/dalton',
  ssh: { username: 'agent', os: 'Linux', distro: 'Windows (Ubuntu 24.04)' },
};
const openPanel = () => renderWithProviders(<FilePanel workspaceId="ws" onClose={() => {}} files={['notes.md']} />);

describe("a workspace's folder in the file panel", () => {
  beforeEach(() => localStorage.clear());

  it('is written as File Explorer opens it, and copied by a click', async () => {
    machine.current = PC;
    openPanel();
    const path = '\\\\wsl$\\My-Desk\\home\\agent\\dalton\\研究';
    const folder = await screen.findByTestId('workspace-folder');
    expect(folder).toHaveTextContent(path);
    await userEvent.click(folder);
    expect(copyText).toHaveBeenCalledWith(path);
  });

  it('is not shown for a cloud computer', async () => {
    machine.current = { computer_id: 'c1', kind: 'docker', name: 'Cloud', status: 'running', root_dir: '/home/workspace' };
    openPanel();
    await screen.findByText('notes.md');
    await waitFor(() => expect(screen.queryByTestId('workspace-folder')).toBeNull());
  });

  it.each([
    ['/Volumes/Work/dalton', { username: 'me', os: 'Darwin' }, '/Volumes/Work/dalton/研究', 'mac'],
    ['/home/me/dalton/', { username: 'me', os: 'Linux', distro: 'Windows (Ubuntu)' }, '/home/me/dalton/研究', 'linux'],
  ])('is the machine path elsewhere: %s', (root_dir, ssh, path, system) => {
    expect(workspaceFolder({ root_dir, ssh } as never, '研究')).toEqual({ path, system });
  });
});
