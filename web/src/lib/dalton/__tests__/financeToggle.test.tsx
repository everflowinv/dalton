/** One button in each tab of Workspace settings switches the shipped finance rows off, and back on. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { renderWithProviders } from '@/test/utils';
import type { SkillInfo } from '@/pages/ChatAgent/utils/api';

const api = vi.hoisted(() => ({
  getSkills: vi.fn(),
  getWorkspaceMcpServers: vi.fn(),
  setWorkspaceSkillEnabled: vi.fn(async (_ws: string, _name: string, _enabled: boolean) => ({})),
  setWorkspaceMcpServerEnabled: vi.fn(async (_ws: string, _name: string, _enabled: boolean) => ({})),
}));
vi.mock('@/pages/ChatAgent/utils/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/pages/ChatAgent/utils/api')>()),
  ...api,
}));
vi.mock('@/config/brand', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/brand')>()),
  isDaltonBuild: true,
}));

import { api as http } from '@/api/client';
import { WorkspaceSettings } from '@/pages/ChatAgent/components/workspaceSettings/WorkspaceSettings';

const skill = (name: string, over: Partial<SkillInfo> = {}): SkillInfo => ({
  name, description: '', tool_count: 0, tools: [], command: null, origin: 'platform',
  enabled: true, editable: false, deletable: false, confirmed: true, plugin_id: null,
  size_bytes: 0, updated_at: null, disabled_scope: null, shadows_inherited: false, ...over,
});
const server = (name: string, origin: string) => ({
  name, origin, transport: 'stdio', enabled: true, editable: false, status: 'connected', error: '',
  tool_count: 0, tools: [], missing_secrets: [], env_refs: [], header_refs: [], description: '', instruction: '',
});

/** What the server's capability answer names; undefined is a server that does not say. */
let finance: { connectors: string[]; skills: string[] } | undefined;

const openSkills = async (skills: SkillInfo[]) => {
  api.getSkills.mockResolvedValue(skills);
  renderWithProviders(<WorkspaceSettings workspaceId="ws-1" workspaceName="Fund Pitch" onClose={vi.fn()} />);
  await userEvent.click(screen.getByRole('tab', { name: /Skills/ }));
  await screen.findByTestId('setting-xlsx');
};

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  finance = { connectors: ['price_data', 'mine'], skills: ['dcf', 'comps', 'taken', 'locked', 'held'] };
  vi.spyOn(http, 'get').mockImplementation(async (url: string) => {
    if (url !== '/api/v1/dalton/capabilities') throw new Error(`not served here: ${url}`);
    return { data: { profile: 'core', capabilities: [], finance_components: finance }, status: 200, statusText: 'OK', headers: {} } as never;
  });
  api.getWorkspaceMcpServers.mockResolvedValue({
    servers: [server('price_data', 'builtin'), server('scrape', 'builtin'), server('mine', 'user')],
    sandbox_running: false, max_servers: 20, config_version: 0,
  });
});

describe('the finance button of Workspace settings', () => {
  it('switches off the shipped finance skills that are on, and nothing else', async () => {
    await openSkills([
      skill('xlsx'), skill('dcf'), skill('comps', { enabled: false, disabled_scope: 'workspace' }),
      skill('taken', { origin: 'user' }),
      // Its whole plugin is off for the account, which no workspace undoes.
      skill('held', { plugin_name: 'research', plugin_enabled: false }),
    ]);
    await userEvent.click(await screen.findByRole('button', { name: 'Turn finance off' }));
    await waitFor(() => expect(api.setWorkspaceSkillEnabled.mock.calls).toEqual([['ws-1', 'dcf', false]]));
  });

  it('switches them all on once none is on', async () => {
    const off = { enabled: false, disabled_scope: 'workspace' as const };
    await openSkills([
      skill('xlsx'), skill('dcf', off), skill('comps', off),
      skill('locked', { enabled: false, disabled_scope: 'user' }),
      skill('held', { ...off, plugin_name: 'research', plugin_enabled: false }),
    ]);
    await userEvent.click(await screen.findByRole('button', { name: 'Turn finance on' }));
    await waitFor(() => expect(api.setWorkspaceSkillEnabled).toHaveBeenCalledTimes(2));
    expect(api.setWorkspaceSkillEnabled.mock.calls.map(([, name, on]) => [name, on]).sort()).toEqual([
      ['comps', true], ['dcf', true],
    ]);
  });

  it('switches the shipped finance connectors, and leaves the general one and the user’s', async () => {
    api.getSkills.mockResolvedValue([]);
    renderWithProviders(<WorkspaceSettings workspaceId="ws-1" workspaceName="Fund Pitch" onClose={vi.fn()} />);
    await userEvent.click(await screen.findByRole('button', { name: 'Turn finance off' }));
    await waitFor(() =>
      expect(api.setWorkspaceMcpServerEnabled.mock.calls).toEqual([['ws-1', 'price_data', false]]),
    );
  });

  it('is away during a search, and until the server has said what is finance', async () => {
    await openSkills([skill('xlsx'), skill('dcf')]);
    await screen.findByRole('button', { name: /^Turn finance/ });
    await userEvent.type(screen.getByRole('searchbox'), 'xlsx');
    expect(screen.queryByRole('button', { name: /^Turn finance/ })).toBeNull();
    await userEvent.clear(screen.getByRole('searchbox'));
    expect(screen.getByRole('button', { name: /^Turn finance/ })).toBeInTheDocument();
  });

  it('is not there without that answer', async () => {
    finance = undefined;
    await openSkills([skill('xlsx'), skill('dcf')]);
    await waitFor(() => expect(http.get).toHaveBeenCalledWith('/api/v1/dalton/capabilities'));
    expect(screen.queryByRole('button', { name: /^Turn finance/ })).toBeNull();
  });
});
