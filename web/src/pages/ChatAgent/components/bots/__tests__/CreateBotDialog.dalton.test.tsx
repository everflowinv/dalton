import { describe, expect, it, vi, beforeEach } from 'vitest';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import '@testing-library/jest-dom';
import { QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { queryKeys } from '@/lib/queryKeys';
import type { BotOptions } from '@/types/bots';
import { useIsMobile } from '@/hooks/useIsMobile';
import CreateBotDialog from '../CreateBotDialog';
import { botsClient, makeBot } from './fixtures';

vi.mock('@/api/bots', () => ({
  listBots: vi.fn(),
  listBotThreads: vi.fn(),
  suggestBot: vi.fn(),
  createBot: vi.fn(),
  updateBot: vi.fn(),
  deleteBot: vi.fn(),
  getBotOptions: vi.fn(),
}));
const WORKSPACES = [
  { workspace_id: 'ws-semis', name: 'Semis coverage' },
  { workspace_id: 'ws-banks', name: 'Banks' },
];
vi.mock('../../../utils/api', () => ({
  createWorkspace: vi.fn(),
  getComputers: async () => ({ computers: [], total: 0 }),
  getWorkspaces: async () => ({ workspaces: WORKSPACES }),
  getWorkspace: async (id: string) => WORKSPACES.find((w) => w.workspace_id === id),
}));
const METADATA: Record<string, { display_name: string; provider: string; reasoning_efforts: string[] }> = {
  'deepseek-flash': { display_name: 'DeepSeek Flash', provider: 'deepseek', reasoning_efforts: ['low', 'high'] },
  'deepseek-pro': { display_name: 'DeepSeek Pro', provider: 'deepseek', reasoning_efforts: ['low', 'high'] },
  'kimi-k3': { display_name: 'Kimi K3', provider: 'moonshot', reasoning_efforts: [] },
};
vi.mock('@/hooks/useAllModels', () => {
  const models = {
    deepseek: { display_name: 'DeepSeek', models: ['deepseek-flash', 'deepseek-pro'] },
    moonshot: { display_name: 'Moonshot', models: ['kimi-k3'] },
  };
  return {
    useAllModels: () => ({
      models, slotModels: models, metadata: METADATA, payers: {}, isLoading: false, taskCostBaseline: null,
    }),
  };
});
vi.mock('@/hooks/useTurnModels', () => ({ useTurnDefaultModel: () => 'deepseek-flash' }));
vi.mock('@/hooks/useFavoriteModels', () => ({ useFavoriteModels: () => ({ models: [], add: vi.fn(), remove: vi.fn() }) }));
vi.mock('@/hooks/useProviderCatalog', () => ({ useProviderCatalog: () => ({ entryFor: () => undefined }) }));
vi.mock('@/hooks/useModelProfile', () => ({
  useEffectiveTuning: (m: string | null) => ({
    efforts: (m && METADATA[m]?.reasoning_efforts) || [],
    effective: { reasoning_effort: 'low', fast_mode: null },
  }),
}));
vi.mock('@/hooks/usePayerLabel', () => ({ usePayerLabel: () => () => '' }));
vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: vi.fn() }));
vi.mock('@/hooks/useAccount', () => ({
  useAccount: () => ({
    organization: null, policy: null, unknown: false, suspended: false, organizationName: null,
    setterName: () => ({ start: '', mid: '' }),
  }),
}));
vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({ isInternal: false }),
}));
let mockDeclaredBotPresets: Array<Record<string, unknown>> = [];
vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({ hasCapability: () => false, botPresets: mockDeclaredBotPresets }),
}));
vi.mock('@/components/botCharacter/BotStudio', () => ({
  BotStudio: ({ look, onChange }: { look: { kind: string }; onChange: (look: unknown) => void }) => (
    <button type="button" onClick={() => onChange({ ...look, hue: 'rose' })}>Make it rose</button>
  ),
}));
import { createBot, getBotOptions, suggestBot } from '@/api/bots';
const mockSuggest = vi.mocked(suggestBot);
const mockCreate = vi.mocked(createBot);

const OPTIONS: BotOptions = {
  profiles: [
    { name: 'general', tool_words: ['web', 'code', 'shell'], switches: ['connectors'] },
    { name: 'area', tool_words: ['web', 'code', 'shell', 'area_data'], switches: ['connectors'] },
  ],
  default_profile: 'area',
  photo_upload: false,
  photo_max_bytes: 5 * 1024 * 1024,
  photo_types: ['image/png'],
};

/** `options: null` leaves the options to be read from the server. */
function renderDialog({ options }: { options?: BotOptions | null } = {}) {
  const onOpenChange = vi.fn();
  const client = botsClient({ bots: [] });
  if (options !== null) client.setQueryData(queryKeys.bots.options(), options ?? { ...OPTIONS, profiles: [OPTIONS.profiles[0]], default_profile: 'general' });
  for (const ws of WORKSPACES) client.setQueryData(queryKeys.workspaces.detail(ws.workspace_id), ws);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/chat']}>
        <CreateBotDialog open onOpenChange={onOpenChange} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { onOpenChange };
}

async function describeIt(text = 'Watch the chip names I follow') {
  await userEvent.type(screen.getByLabelText('What should it do for you?'), text);
  await userEvent.click(screen.getByRole('button', { name: 'Continue' }));
}

const handleField = () => screen.getByLabelText('Handle') as HTMLInputElement;

describe('CreateBotDialog (Dalton bot presets)', () => {
  const box = () => screen.getByLabelText('What should it do for you?') as HTMLTextAreaElement;

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useIsMobile).mockReturnValue(false);
    mockDeclaredBotPresets = [];
  });

  // base presets and plugin-declared presets are shown together
  it('shows base presets alongside plugin-declared presets, even before options load', async () => {
    mockDeclaredBotPresets = [
      {
        id: 'research-director',
        handle: 'director',
        name: { 'zh-CN': '研究总监', 'en-US': 'Chief of Staff' },
        summary: { 'zh-CN': '统筹', 'en-US': 'Coordinates' },
        description: { 'zh-CN': '统筹我所有工作区', 'en-US': 'Coordinate research across workspaces' },
        work_style: 'auto',
        reply_style: 'one_answer',
      },
    ];
    renderDialog({ options: OPTIONS });
    const group = screen.getByRole('group', { name: 'Start from' });
    expect(within(group).getAllByRole('button').map((b) => b.textContent)).toEqual([
      'General assistant',
      'Writing partner',
      'Researcher',
      'Area',
      'Chief of Staff',
    ]);
    cleanup();

    vi.mocked(getBotOptions).mockReturnValueOnce(new Promise(() => {}));
    renderDialog({ options: null });
    const loadingGroup = screen.getByRole('group', { name: 'Start from' });
    expect(within(loadingGroup).getAllByRole('button').map((b) => b.textContent)).toEqual([
      'General assistant',
      'Writing partner',
      'Researcher',
      'Chief of Staff',
    ]);
  });

  // plugin-declared presets join the chip row and fill description/name/handle/styles
  it('appends plugin-declared presets into the chip row and applies their fields with default profile', async () => {
    mockDeclaredBotPresets = [
      {
        id: 'research-director',
        handle: 'director',
        name: { 'zh-CN': '研究总监', 'en-US': 'Chief of Staff' },
        summary: { 'zh-CN': '统筹', 'en-US': 'Coordinates' },
        description: { 'zh-CN': '统筹我所有工作区', 'en-US': 'Coordinate research across workspaces' },
        work_style: 'auto',
        reply_style: 'one_answer',
      },
    ];
    mockCreate.mockResolvedValueOnce(makeBot({ thread_id: 't-new' }));
    mockSuggest.mockResolvedValueOnce({ suggestions: [{ name: 'Alt', handle: 'alt' }], workspace_id: 'ws-semis' });
    renderDialog({ options: OPTIONS });
    const group = screen.getByRole('group', { name: 'Start from' });
    expect(within(group).getAllByRole('button').map((b) => b.textContent)).toEqual([
      'General assistant',
      'Writing partner',
      'Researcher',
      'Area',
      'Chief of Staff',
    ]);
    await userEvent.click(within(group).getByRole('button', { name: 'Chief of Staff' }));
    expect(box().value).toBe('Coordinate research across workspaces');
    await userEvent.click(screen.getByRole('button', { name: 'Continue' }));
    expect(await screen.findByLabelText('Name')).toHaveValue('Chief of Staff');
    expect(handleField()).toHaveValue('director');
    await userEvent.click(screen.getByRole('button', { name: 'Create bot' }));
    await waitFor(() => expect(mockCreate).toHaveBeenCalled());
    expect(mockCreate.mock.calls[0][0]).toMatchObject({
      name: 'Chief of Staff',
      handle: 'director',
      description: 'Coordinate research across workspaces',
      settings: expect.objectContaining({
        work_style: 'auto',
        reply_style: 'one_answer',
      }),
    });
    expect(mockCreate.mock.calls[0][0].workspace_id).toBeUndefined();
    expect(mockCreate.mock.calls[0][0].settings?.profile).toBeUndefined();
  });

  // toggling a declared preset on then off preserves a user-chosen hands-to workspace
  it('preserves a user-chosen hands-to workspace after toggling a declared preset on and off', async () => {
    mockDeclaredBotPresets = [
      {
        id: 'research-director',
        handle: 'director',
        name: { 'zh-CN': '研究总监', 'en-US': 'Chief of Staff' },
        summary: { 'zh-CN': '统筹', 'en-US': 'Coordinates' },
        description: { 'zh-CN': '统筹我所有工作区', 'en-US': 'Coordinate research across workspaces' },
        work_style: 'auto',
        reply_style: 'one_answer',
      },
    ];
    mockCreate.mockResolvedValueOnce(makeBot({ thread_id: 't-new' }));
    mockSuggest.mockResolvedValue({ suggestions: [{ name: 'Alt', handle: 'alt' }], workspace_id: null });
    renderDialog({ options: { ...OPTIONS, profiles: [OPTIONS.profiles[1]] } });
    await describeIt('Custom description');
    await userEvent.click(screen.getByRole('button', { name: 'Customize' }));
    await userEvent.selectOptions(screen.getByLabelText('Hands work to'), 'ws-semis');
    await userEvent.click(screen.getByRole('button', { name: 'Done' }));

    await userEvent.click(screen.getByRole('button', { name: 'Back' }));
    const group = screen.getByRole('group', { name: 'Start from' });
    const chip = within(group).getByRole('button', { name: 'Chief of Staff' });
    await userEvent.click(chip);
    await userEvent.click(chip);
    await userEvent.click(screen.getByRole('button', { name: 'Continue' }));
    await userEvent.click(screen.getByRole('button', { name: 'Create bot' }));
    await waitFor(() => expect(mockCreate).toHaveBeenCalled());
    expect(mockCreate.mock.calls[0][0].workspace_id).toBe('ws-semis');
  });
});
