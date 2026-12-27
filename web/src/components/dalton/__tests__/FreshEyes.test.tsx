import React, { createRef } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import '@testing-library/jest-dom';
import i18n from '@/i18n';
import type { CapabilityId } from '@/hooks/useCapabilities';
import type { FreshEyesOptionsResponse, FreshEyesRecord, FreshEyesStreamOptions } from '@/lib/dalton/freshEyesApi';
import { FreshEyesProvider, freshEyesQueryKey, writeFreshEyesRecord } from '@/lib/dalton/freshEyesStore';
import { DEFAULT_TRANSCRIPT_DISPLAY, TranscriptDisplayContext } from '@/lib/transcriptDisplay';
import { MessageActionsProvider } from '@/pages/ChatAgent/components/messageList/MessageActionsContext';
import { ProjectedBubble } from '@/pages/ChatAgent/components/messageList/__tests__/projected';
import { loadConversationHistory } from '@/pages/ChatAgent/session/history/replayHistory';
import { buildRuntime, makeDeps } from '@/pages/ChatAgent/session/history/__tests__/replayHarness';
import type { ChatMessage } from '@/types/chat';
import type { MessageRecord } from '@/pages/ChatAgent/components/messageList/types';
import { MessageSelectionQuote } from '@/pages/ChatAgent/components/selectionQuote/MessageSelectionQuote';
import { FreshEyesAction } from '../FreshEyesAction';
import { FreshEyesCards } from '../FreshEyesCards';

const TURN_BUBBLES = [
  { id: 'a1', role: 'assistant', content: 'Part 1', turnIndex: 0 },
  { id: 'a2', role: 'assistant', content: 'Part 2', turnIndex: 0, isSteering: true },
] as unknown as readonly ChatMessage[];

const h = vi.hoisted(() => ({
  isMobile: false,
  fetchOptions: vi.fn(),
  listFreshEyes: vi.fn(),
  getFreshEyes: vi.fn(),
  createFreshEyes: vi.fn(),
  stopFreshEyes: vi.fn(),
  retryFreshEyes: vi.fn(),
  openStream: vi.fn(),
  forwardReply: vi.fn(),
  fetchBindings: vi.fn(),
  prefWrite: vi.fn().mockResolvedValue({ status: 'saved' }),
  savedPref: null as { model_name: string; reasoning_effort: string | null } | null,
  toast: vi.fn(),
  sendPrompt: vi.fn(),
  replayThreadHistory: vi.fn(),
  modelOptions: {
    defaultModel: 'gpt-5',
    validModelNames: new Set(['claude-sonnet-4', 'gpt-5', 'claude-code-sonnet', 'ag-pro-low', 'ag-pro-high']),
    isLoading: false,
    list: {
      metadata: {
        'claude-sonnet-4': {
          display_name: 'Claude Sonnet 4',
          provider: 'anthropic',
          reasoning_efforts: ['low', 'medium', 'high'],
          reasoning_effort_default: 'medium',
        },
        'claude-code-sonnet': {
          display_name: 'Claude Code Sonnet',
          provider: 'claude-code',
          sdk: 'claude-code',
          reasoning_efforts: ['medium'],
          reasoning_effort_default: 'medium',
        },
        'gpt-5': {
          display_name: 'GPT-5',
          provider: 'openai',
          reasoning_efforts: ['low', 'medium', 'high'],
          reasoning_effort_default: 'high',
        },
        'ag-pro-low': {
          display_name: 'AG Pro (Low)',
          provider: 'google',
        },
        'ag-pro-high': {
          display_name: 'AG Pro (High)',
          provider: 'google',
        },
      } as Record<string, Record<string, unknown>>,
      rawMetadata: {
        'claude-sonnet-4': { input_modalities: ['text', 'image', 'pdf'] },
        'gpt-5': { input_modalities: ['text', 'image', 'pdf'] },
        'ag-pro-low': { provider: 'antigravity-oauth', input_modalities: ['text'] },
        'ag-pro-high': { provider: 'antigravity-oauth', input_modalities: ['text'] },
      } as Record<string, Record<string, unknown>>,
      seriesCatalog: undefined as unknown,
      selectableSeries: [] as unknown[],
      customModels: [] as unknown[],
      payers: {
        'claude-sonnet-4': 'credits',
        'claude-code-sonnet': 'credits',
        'gpt-5': 'credits',
        'ag-pro-low': 'credits',
        'ag-pro-high': 'credits',
      },
      groups: [
        { id: 'anthropic', label: 'Anthropic', connections: [{ id: 'credits', models: ['claude-sonnet-4', 'claude-code-sonnet'], payer: 'credits' }] },
        { id: 'openai', label: 'OpenAI', connections: [{ id: 'credits', models: ['gpt-5'], payer: 'credits' }] },
      ],
      favorites: [] as string[],
      onToggleFavorite: vi.fn(),
      rowStatus: () => ({}),
    },
  },
}));

vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => h.isMobile }));
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'light' }) }));
vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: null }) }));
vi.mock('@/hooks/useFeatures', () => ({ useFeatureEnabled: () => false }));
vi.mock('@/hooks/useModelPickerOptions', () => ({
  useModelPickerOptions: () => h.modelOptions,
}));
vi.mock('@/hooks/usePreferenceKey', () => ({
  usePreferenceKey: () => ({
    value: h.savedPref,
    isLoaded: true,
    write: (fn: (prev: unknown) => { next: { model_name: string; reasoning_effort: string | null } }) => {
      const outcome = fn(h.savedPref);
      return h.prefWrite(outcome.next);
    },
  }),
}));
vi.mock('@/pages/ChatAgent/contexts/WorkspaceContext', () => ({
  useWorkspaceId: () => 'ws-1',
  useWorkspaceFolders: () => null,
}));
vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilities: new Set<CapabilityId>(['channel_gateway', 'channel_feishu']),
    hasCapability: (c: CapabilityId) => c === 'channel_gateway' || c === 'channel_feishu',
    capabilityState: () => 'enabled',
  }),
}));
vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonChannelBindings: () => h.fetchBindings(),
}));
vi.mock('@/lib/dalton/forwardReplyApi', () => ({
  forwardReply: (body: unknown) => h.forwardReply(body),
}));
vi.mock('@/pages/ChatAgent/utils/api', () => ({
  replayThreadHistory: (threadId: string, onEvent: (e: Record<string, unknown>) => void) =>
    h.replayThreadHistory(threadId, onEvent),
}));
vi.mock('@/components/ui/use-toast', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/ui/use-toast')>();
  return { ...actual, toast: (opts: unknown) => h.toast(opts) };
});
vi.mock('@/lib/dalton/freshEyesListApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/freshEyesListApi')>();
  return {
    ...actual,
    listFreshEyes: (...args: unknown[]) => h.listFreshEyes(...args),
  };
});
vi.mock('@/lib/dalton/freshEyesApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/freshEyesApi')>();
  return {
    ...actual,
    fetchFreshEyesOptions: (...args: unknown[]) => h.fetchOptions(...args),
    getFreshEyes: (...args: unknown[]) => h.getFreshEyes(...args),
    createFreshEyes: (...args: unknown[]) => h.createFreshEyes(...args),
    stopFreshEyes: (...args: unknown[]) => h.stopFreshEyes(...args),
    retryFreshEyes: (...args: unknown[]) => h.retryFreshEyes(...args),
    openFreshEyesStream: (id: string, opts: FreshEyesStreamOptions) => h.openStream(id, opts),
  };
});

function makeRecord(overrides: Partial<FreshEyesRecord> = {}): FreshEyesRecord {
  return {
    fresh_eyes_id: 'fe-1',
    parent_thread_id: 'thread-1',
    parent_response_id: 'resp-0',
    parent_turn_index: 0,
    user_id: 'u-1',
    question: 'Original question?',
    question_modified: false,
    attachment_refs: [],
    model_name: 'gpt-5',
    reasoning_effort: 'high',
    current_attempt_id: 'att-1',
    status: 'completed',
    reply_text: 'Independent analysis result.',
    process_items: [],
    sources: [{ title: 'Q4 Filing', url: 'https://example.com/q4', date: '2026-12-01' }],
    error: null,
    usage: null,
    created_at: '2026-12-22T12:00:00Z',
    completed_at: '2026-12-22T12:00:12Z',
    ...overrides,
  };
}

function makeQueryClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function wrap(
  node: React.ReactElement,
  client = makeQueryClient(),
  threadId = 'thread-1',
  active = true,
  messages: readonly ChatMessage[] = TURN_BUBBLES,
) {
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <TranscriptDisplayContext value={DEFAULT_TRANSCRIPT_DISPLAY}>
          <MessageActionsProvider actions={{ reportThreadId: threadId, widgetPrompts: { sendPrompt: h.sendPrompt } }}>
            <FreshEyesProvider threadId={threadId} active={active} messages={{ get: () => [...messages] }}>
              {node}
            </FreshEyesProvider>
          </MessageActionsProvider>
        </TranscriptDisplayContext>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

function makeAssistantMessage(overrides: Partial<Record<string, unknown>> = {}): MessageRecord {
  return {
    id: 'history-assistant-0',
    role: 'assistant',
    content: 'Main answer prose.',
    contentType: 'text',
    turnIndex: 0,
    runId: 'resp-0',
    isHistory: true,
    isStreaming: false,
    timestamp: new Date('2026-12-22T12:00:00Z'),
    contentSegments: [{ type: 'text', content: 'Main answer prose.', order: 0 }],
    reasoningProcesses: {},
    toolCallProcesses: {},
    ...overrides,
  } as MessageRecord;
}

describe('FreshEyesAction popover & mobile dialog', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.isMobile = false;
    h.savedPref = null;
    h.modelOptions.list.seriesCatalog = undefined;
    h.modelOptions.list.selectableSeries = [];
    h.fetchOptions.mockReset().mockResolvedValue({
      question: 'What is NVDA fair value?',
      turn_model: 'claude-sonnet-4',
      attachments: [
        { index: 0, name: 'deck.pdf', mime_type: 'application/pdf', size: 2048, kind: 'pdf' },
        { index: 1, name: 'huge.pdf', mime_type: 'application/pdf', size: 12_000_000, kind: 'unsupported' },
      ],
      claude_code_available: false,
    } satisfies FreshEyesOptionsResponse);
    h.createFreshEyes.mockReset().mockResolvedValue(makeRecord({ fresh_eyes_id: 'fe-new', question: 'What is NVDA fair value?' }));
    h.prefWrite.mockReset().mockResolvedValue({ status: 'saved' });
    h.listFreshEyes.mockReset().mockResolvedValue([]);
    h.toast.mockReset();
  });

  it('opens desktop Popover, pre-fills question, excludes unsupported attachment, picks different vendor, and saves preference', async () => {
    const user = userEvent.setup();
    const client = makeQueryClient();
    wrap(
      <FreshEyesAction
        threadId="thread-1"
        turnIndex={0}
        responseId="resp-0"
        turnModel={{ id: 'claude-sonnet-4' }}
        buttonClassName="tap-target"
        iconClassName="h-3.5 w-3.5"
        iconStyle={{}}
      />,
      client,
    );

    await user.click(screen.getByTestId('fresh-eyes-trigger'));
    await waitFor(() => expect(screen.getByDisplayValue('What is NVDA fair value?')).toBeInTheDocument());

    expect(screen.getByTestId('fresh-eyes-attachment-0')).toHaveTextContent('deck.pdf');
    expect(screen.getByTestId('fresh-eyes-attachment-1')).toHaveTextContent('这份附件无法带入');
    expect(screen.getByTestId('fresh-eyes-model-trigger')).toHaveTextContent('GPT-5');

    await user.click(screen.getByRole('button', { name: '开始' }));

    await waitFor(() => expect(h.createFreshEyes).toHaveBeenCalledTimes(1));
    expect(h.createFreshEyes).toHaveBeenCalledWith({
      parent_thread_id: 'thread-1',
      parent_response_id: 'resp-0',
      question: 'What is NVDA fair value?',
      model_name: 'gpt-5',
      reasoning_effort: 'high',
      attachment_indexes: [0],
    });
    expect(h.prefWrite).toHaveBeenCalledWith({ model_name: 'gpt-5', reasoning_effort: 'high' });
  });

  it('allows removing attachments and opens a bottom Dialog on mobile without duplicate safe-area padding', async () => {
    h.isMobile = true;
    const user = userEvent.setup();
    wrap(
      <FreshEyesAction
        threadId="thread-1"
        turnIndex={0}
        responseId="resp-0"
        turnModel={{ id: 'claude-sonnet-4' }}
        buttonClassName="tap-target"
        iconClassName="h-3.5 w-3.5"
        iconStyle={{}}
      />,
    );

    await user.click(screen.getByTestId('fresh-eyes-trigger'));
    const dialog = await screen.findByRole('dialog');
    expect(dialog).toBeInTheDocument();
    expect(dialog.className).toContain('rounded-t-3xl');
    expect(dialog.className).not.toContain('pb-[calc(1rem+env(safe-area-inset-bottom))]');

    await waitFor(() => expect(screen.getByTestId('fresh-eyes-attachment-0')).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: '移除附件 deck.pdf' }));
    expect(screen.queryByTestId('fresh-eyes-attachment-0')).toBeNull();

    await user.click(screen.getByRole('button', { name: '开始' }));
    await waitFor(() =>
      expect(h.createFreshEyes).toHaveBeenCalledWith(expect.objectContaining({ attachment_indexes: [] })),
    );
  });

  it('submits the variant model key when switching effort on an Antigravity series model and re-checks attachment modalities', async () => {
    h.savedPref = { model_name: 'ag-pro-low', reasoning_effort: null };
    h.fetchOptions.mockResolvedValueOnce({
      question: 'Check image?',
      turn_model: 'claude-sonnet-4',
      attachments: [{ index: 0, name: 'chart.png', mime_type: 'image/png', size: 4096, kind: 'image' }],
      claude_code_available: false,
    });
    const seriesEntry = {
      series_id: 'ag-pro',
      display_name: 'AG Pro',
      provider: 'antigravity-oauth',
      default_effort: 'low',
      variants: { low: 'ag-pro-low', high: 'ag-pro-high' },
    };
    h.modelOptions.list.seriesCatalog = {
      series: [seriesEntry],
      byVariantKey: {
        'ag-pro-low': { series: seriesEntry, effort: 'low' },
        'ag-pro-high': { series: seriesEntry, effort: 'high' },
      },
    };
    h.modelOptions.list.selectableSeries = [
      {
        seriesId: 'ag-pro',
        displayName: 'AG Pro',
        provider: 'google',
        defaultEffort: 'low',
        efforts: ['low', 'high'],
        variants: { low: 'ag-pro-low', high: 'ag-pro-high' },
      },
    ];
    h.modelOptions.list.groups = [
      ...h.modelOptions.list.groups,
      { id: 'google', label: 'Google', connections: [{ id: 'credits', models: ['ag-pro-low', 'ag-pro-high'], payer: 'credits' }] },
    ];

    const user = userEvent.setup();
    wrap(
      <FreshEyesAction
        threadId="thread-1"
        turnIndex={0}
        responseId="resp-0"
        turnModel={{ id: 'claude-sonnet-4' }}
        buttonClassName="tap-target"
        iconClassName="h-3.5 w-3.5"
        iconStyle={{}}
      />,
    );

    await user.click(screen.getByTestId('fresh-eyes-trigger'));
    await waitFor(() => expect(screen.getByTestId('fresh-eyes-attachment-0')).toHaveTextContent('这份附件无法带入'));
    await user.click(screen.getByTestId('fresh-eyes-model-trigger'));
    const highOption = await screen.findByRole('menuitemradio', { name: /高|High/i });
    await user.click(highOption);
    await user.click(screen.getByRole('button', { name: '开始' }));

    await waitFor(() =>
      expect(h.createFreshEyes).toHaveBeenCalledWith(
        expect.objectContaining({
          model_name: 'ag-pro-high',
          reasoning_effort: null,
          attachment_indexes: [],
        }),
      ),
    );
    // Restore groups
    h.modelOptions.list.groups = h.modelOptions.list.groups.slice(0, 2);
  });

  it('hides Claude Code models from the picker when claude_code_available is false', async () => {
    const user = userEvent.setup();
    wrap(
      <FreshEyesAction
        threadId="thread-1"
        turnIndex={0}
        responseId="resp-0"
        turnModel={{ id: 'claude-sonnet-4' }}
        buttonClassName="tap-target"
        iconClassName="h-3.5 w-3.5"
        iconStyle={{}}
      />,
    );

    await user.click(screen.getByTestId('fresh-eyes-trigger'));
    await waitFor(() => expect(screen.getByTestId('fresh-eyes-model-trigger')).toBeInTheDocument());
    await user.click(screen.getByTestId('fresh-eyes-model-trigger'));
    expect(screen.queryByText('Claude Code Sonnet')).toBeNull();
  });
});

describe('FreshEyesCards states & actions', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.stopFreshEyes.mockReset();
    h.retryFreshEyes.mockReset();
    h.getFreshEyes.mockReset();
    h.createFreshEyes.mockReset();
    h.openStream.mockReset().mockResolvedValue({ ended: true, aborted: false, lastEventId: null });
    h.forwardReply.mockReset().mockResolvedValue({ status: 'sent', code: null });
    h.fetchBindings.mockReset().mockResolvedValue({
      bindings: { feishu: { linked: true }, discord: { linked: false }, weixin: { linked: false } },
      weixin_account: null,
    });
    h.sendPrompt.mockReset();
    h.toast.mockReset();
  });

  it('preserves streamed body when Stop returns empty reply_text, and prefers server text when longer', async () => {
    let emitFrame!: (frame: { id: string | null; event: string; data: Record<string, unknown> }) => void;
    h.openStream.mockImplementationOnce((_id: string, opts: FreshEyesStreamOptions) => {
      emitFrame = opts.onFrame;
      return new Promise(() => {});
    });
    const client = makeQueryClient();
    const running = makeRecord({ fresh_eyes_id: 'fe-stop', status: 'in_progress', reply_text: '' });
    client.setQueryData(freshEyesQueryKey('thread-1'), [running]);
    h.stopFreshEyes.mockResolvedValueOnce(makeRecord({ fresh_eyes_id: 'fe-stop', status: 'cancelled', reply_text: '' }));

    const user = userEvent.setup();
    const view = wrap(
      <FreshEyesCards
        records={[running]}
        threadId="thread-1"
        turnIndex={0}
      />,
      client,
    );

    act(() => {
      emitFrame({ id: '1', event: 'message_chunk', data: { content_type: 'text', content: 'Keep this text' } });
    });
    expect(await screen.findByText('Keep this text')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '停止' }));
    await waitFor(() => expect(h.stopFreshEyes).toHaveBeenCalledWith('fe-stop'));
    let stored = client.getQueryData<FreshEyesRecord[]>(freshEyesQueryKey('thread-1'));
    expect(stored?.[0].reply_text).toBe('Keep this text');
    expect(stored?.[0].status).toBe('cancelled');
    view.unmount();

    // When Stop returns longer text than local streamed chunk, prefer the longer server text
    const client2 = makeQueryClient();
    const running2 = makeRecord({ fresh_eyes_id: 'fe-stop-long', status: 'in_progress', reply_text: '' });
    client2.setQueryData(freshEyesQueryKey('thread-1'), [running2]);
    let emitFrame2!: (frame: { id: string | null; event: string; data: Record<string, unknown> }) => void;
    h.openStream.mockImplementationOnce((_id: string, opts: FreshEyesStreamOptions) => {
      emitFrame2 = opts.onFrame;
      return new Promise(() => {});
    });
    h.stopFreshEyes.mockResolvedValueOnce(
      makeRecord({ fresh_eyes_id: 'fe-stop-long', status: 'cancelled', reply_text: 'Complete server stopped text' }),
    );
    wrap(
      <FreshEyesCards
        records={[running2]}
        threadId="thread-1"
        turnIndex={0}
      />,
      client2,
    );
    act(() => {
      emitFrame2({ id: '1', event: 'message_chunk', data: { content_type: 'text', content: 'Short' } });
    });
    await user.click(screen.getByRole('button', { name: '停止' }));
    await waitFor(() => expect(h.stopFreshEyes).toHaveBeenCalledWith('fe-stop-long'));
    stored = client2.getQueryData<FreshEyesRecord[]>(freshEyesQueryKey('thread-1'));
    expect(stored?.[0].reply_text).toBe('Complete server stopped text');
  });

  it('prevents a late stale list fetch from overwriting a newer record via writeFreshEyesRecord', async () => {
    const client = makeQueryClient();
    const existing = makeRecord({ fresh_eyes_id: 'fe-existing', status: 'completed', reply_text: 'Old server card' });
    let resolveList!: (items: FreshEyesRecord[]) => void;
    const staleListPromise = new Promise<FreshEyesRecord[]>((resolve) => {
      resolveList = resolve;
    });
    h.listFreshEyes.mockReset().mockReturnValueOnce(staleListPromise);

    const queryPromise = client.fetchQuery({
      queryKey: freshEyesQueryKey('thread-1'),
      queryFn: () => h.listFreshEyes('thread-1'),
    });

    const newer = makeRecord({ fresh_eyes_id: 'fe-new', status: 'completed', reply_text: 'Fresh state' });
    const writePromise = writeFreshEyesRecord(client, newer);

    resolveList([
      existing,
      makeRecord({ fresh_eyes_id: 'fe-new', status: 'in_progress', reply_text: 'Stale' }),
    ]);
    await queryPromise.catch(() => {});
    await writePromise;

    const stored = client.getQueryData<FreshEyesRecord[]>(freshEyesQueryKey('thread-1'));
    expect(stored?.find((r) => r.fresh_eyes_id === 'fe-existing')?.reply_text).toBe('Old server card');
    expect(stored?.find((r) => r.fresh_eyes_id === 'fe-new')?.reply_text).toBe('Fresh state');
    expect(h.listFreshEyes).toHaveBeenCalledTimes(1);
  });

  it('waits for initial full list before merging when writing before the first list arrives', async () => {
    const client = makeQueryClient();
    const existing = makeRecord({ fresh_eyes_id: 'fe-server-1', status: 'completed', reply_text: 'From server' });
    h.listFreshEyes.mockReset().mockResolvedValueOnce([existing]);

    const created = makeRecord({ fresh_eyes_id: 'fe-created-2', status: 'in_progress', reply_text: '' });
    await writeFreshEyesRecord(client, created);

    const stored = client.getQueryData<FreshEyesRecord[]>(freshEyesQueryKey('thread-1'));
    expect(h.listFreshEyes).toHaveBeenCalledTimes(1);
    expect(stored?.map((r) => r.fresh_eyes_id)).toEqual(['fe-server-1', 'fe-created-2']);
  });

  it('disables Compare while main turn is live and sends full multi-bubble text when settled', async () => {
    const user = userEvent.setup();
    const { rerender } = wrap(
      <FreshEyesCards
        records={[makeRecord({ fresh_eyes_id: 'fe-1', reply_text: 'Fresh view.' })]}
        threadId="thread-1"
        turnIndex={0}
        mainTurnLive
        onCompare={h.sendPrompt}
      />,
    );

    const compareBtn = screen.getByRole('button', { name: '对照两份回答' });
    expect(compareBtn).toBeDisabled();

    rerender(
      <MemoryRouter>
        <QueryClientProvider client={makeQueryClient()}>
          <TranscriptDisplayContext value={DEFAULT_TRANSCRIPT_DISPLAY}>
            <MessageActionsProvider actions={{ reportThreadId: 'thread-1', widgetPrompts: { sendPrompt: h.sendPrompt } }}>
              <FreshEyesProvider threadId="thread-1" active messages={{ get: () => [...TURN_BUBBLES] }}>
                <FreshEyesCards
                  records={[makeRecord({ fresh_eyes_id: 'fe-1', reply_text: 'Fresh view.' })]}
                  threadId="thread-1"
                  turnIndex={0}
                  mainTurnLive={false}
                  onCompare={h.sendPrompt}
                />
              </FreshEyesProvider>
            </MessageActionsProvider>
          </TranscriptDisplayContext>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    await user.click(screen.getByRole('button', { name: '对照两份回答' }));
    expect(h.sendPrompt).toHaveBeenCalledWith(expect.stringContaining('<quote source="主回答">Part 1\n\nPart 2</quote>'));
  });

  it('shows unavailable notice without reconnect button on 403/404 stream refusal', async () => {
    h.openStream.mockResolvedValueOnce({ ended: false, aborted: false, forbiddenOrGone: true, lastEventId: null });
    wrap(
      <FreshEyesCards
        records={[makeRecord({ fresh_eyes_id: 'fe-403', status: 'in_progress', reply_text: '' })]}
        threadId="thread-1"
        turnIndex={0}
      />,
    );

    expect(await screen.findByText('无权查看或已删除')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重新连接' })).toBeNull();
  });

  it('shows disconnected notice with manual reconnect and clears it when switching away and back', async () => {
    h.openStream
      .mockResolvedValueOnce({ ended: false, aborted: false, exhausted: true, lastEventId: null })
      .mockImplementationOnce(() => new Promise(() => {}));
    h.getFreshEyes.mockResolvedValueOnce(makeRecord({ fresh_eyes_id: 'fe-disc', status: 'in_progress', reply_text: 'Keep going' }));

    const client = makeQueryClient();
    const rec = makeRecord({ fresh_eyes_id: 'fe-disc', status: 'in_progress', reply_text: 'Keep going' });
    const { rerender } = wrap(
      <FreshEyesCards
        records={[rec]}
        threadId="thread-1"
        turnIndex={0}
      />,
      client,
    );

    expect(await screen.findByText('连接已断开')).toBeInTheDocument();

    // Switch away then back: banner clears and stream resumes
    const renderWithActive = (isActive: boolean) => (
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <TranscriptDisplayContext value={DEFAULT_TRANSCRIPT_DISPLAY}>
            <MessageActionsProvider actions={{ reportThreadId: 'thread-1', widgetPrompts: { sendPrompt: h.sendPrompt } }}>
              <FreshEyesProvider threadId="thread-1" active={isActive} messages={{ get: () => [...TURN_BUBBLES] }}>
                <FreshEyesCards
                  records={[rec]}
                  threadId="thread-1"
                  turnIndex={0}
                />
              </FreshEyesProvider>
            </MessageActionsProvider>
          </TranscriptDisplayContext>
        </QueryClientProvider>
      </MemoryRouter>
    );
    rerender(renderWithActive(false));
    rerender(renderWithActive(true));
    await waitFor(() => expect(screen.queryByText('连接已断开')).toBeNull());
    await waitFor(() => expect(h.openStream).toHaveBeenCalledTimes(2));
  });

  it('settles from the server row when the closing frame arrives after a reconnect', async () => {
    let emitEnd!: FreshEyesStreamOptions['onRunEnd'];
    h.openStream.mockImplementationOnce((_id: string, opts: FreshEyesStreamOptions) => {
      emitEnd = opts.onRunEnd;
      return new Promise(() => {});
    });
    const client = makeQueryClient();
    const running = makeRecord({ fresh_eyes_id: 'fe-late', status: 'in_progress', reply_text: '' });
    client.setQueryData(freshEyesQueryKey('thread-1'), [running]);
    const sources = [{ source_type: 'web_fetch', identifier: 'https://example.com/a', title: 'Report A' }];
    h.getFreshEyes.mockResolvedValueOnce(makeRecord({ fresh_eyes_id: 'fe-late', status: 'cancelled', reply_text: 'Whole text', sources }));
    wrap(<FreshEyesCards records={[running]} threadId="thread-1" turnIndex={0} />, client);

    await act(async () => {
      emitEnd({ fresh_eyes_id: 'fe-late', attempt_id: 'att-1', status: 'cancelled', reply_text: 'Whole text', error: null });
    });

    await waitFor(() => {
      const stored = client.getQueryData<FreshEyesRecord[]>(freshEyesQueryKey('thread-1'));
      expect(stored?.[0]).toMatchObject({ status: 'cancelled', reply_text: 'Whole text', sources });
    });
  });

  it('shows the newer attempt when the card was retried elsewhere while it settled', async () => {
    let opts!: FreshEyesStreamOptions;
    h.openStream.mockImplementationOnce((_id: string, o: FreshEyesStreamOptions) => {
      opts = o;
      return new Promise(() => {});
    });
    const client = makeQueryClient();
    const running = makeRecord({ fresh_eyes_id: 'fe-two', status: 'in_progress', current_attempt_id: 'att-1', reply_text: '' });
    client.setQueryData(freshEyesQueryKey('thread-1'), [running]);
    h.getFreshEyes.mockResolvedValueOnce(
      makeRecord({ fresh_eyes_id: 'fe-two', status: 'error', current_attempt_id: 'att-2', reply_text: '' }),
    );
    wrap(<FreshEyesCards records={[running]} threadId="thread-1" turnIndex={0} />, client);

    await act(async () => {
      opts.onFrame({ id: '1', event: 'message_chunk', data: { content_type: 'text', content: 'First attempt' } });
      opts.onRunEnd({ fresh_eyes_id: 'fe-two', attempt_id: 'att-1', status: 'completed', error: null });
    });

    await waitFor(() => {
      const stored = client.getQueryData<FreshEyesRecord[]>(freshEyesQueryKey('thread-1'));
      expect(stored?.[0]).toMatchObject({ status: 'error', current_attempt_id: 'att-2', reply_text: '' });
    });
  });

  it('coalesces rapid streamed chunks per animation frame and flushes all text before run_end', async () => {
    let emitFrame!: (frame: { id: string | null; event: string; data: Record<string, unknown> }) => void;
    let emitEnd!: (payload: { fresh_eyes_id: string; attempt_id: string; status: 'completed'; error: null }) => void;
    h.openStream.mockImplementationOnce((_id: string, opts: FreshEyesStreamOptions) => {
      emitFrame = opts.onFrame;
      emitEnd = opts.onRunEnd;
      return new Promise(() => {});
    });

    wrap(
      <FreshEyesCards
        records={[makeRecord({ fresh_eyes_id: 'fe-raf', status: 'in_progress', reply_text: '' })]}
        threadId="thread-1"
        turnIndex={0}
      />,
    );

    await act(async () => {
      emitFrame({ id: '1', event: 'message_chunk', data: { content_type: 'text', content: 'Hel' } });
      emitFrame({ id: '2', event: 'message_chunk', data: { content_type: 'text', content: 'lo ' } });
      emitFrame({ id: '3', event: 'message_chunk', data: { content_type: 'text', content: 'world!' } });
      emitEnd({ fresh_eyes_id: 'fe-raf', attempt_id: 'att-1', status: 'completed', error: null });
    });

    expect(await screen.findByText('Hello world!')).toBeInTheDocument();
  });

  it('renders multiple cards, known error without duplicate server text, retry on cancelled, and SourcesPanel', async () => {
    h.retryFreshEyes.mockResolvedValueOnce(makeRecord({ fresh_eyes_id: 'fe-can', status: 'in_progress', current_attempt_id: 'att-2' }));
    const user = userEvent.setup();
    wrap(
      <FreshEyesCards
        records={[
          makeRecord({ fresh_eyes_id: 'fe-1', status: 'error', reply_text: 'Partial', error: { type: 'credit_stop', message: '重复说明' } }),
          makeRecord({ fresh_eyes_id: 'fe-can', status: 'cancelled', reply_text: 'Stopped text' }),
          makeRecord({
            fresh_eyes_id: 'fe-src',
            status: 'completed',
            question_modified: true,
            reply_text: 'With sources',
            sources: [{ source_type: 'web_fetch', identifier: 'https://example.com/a', title: 'Report A' }],
          }),
        ]}
        threadId="thread-1"
        turnIndex={0}
      />,
    );

    expect(screen.getByText('独立回答 #1')).toBeInTheDocument();
    expect(screen.getByText('独立回答 #2')).toBeInTheDocument();
    expect(screen.getByText('已修改问题')).toBeInTheDocument();
    expect(screen.getByText('额度已用完，前面生成的内容已保留。')).toBeInTheDocument();
    expect(screen.queryByText(/重复说明/)).toBeNull();

    const retryButtons = screen.getAllByRole('button', { name: '重试' });
    await user.click(retryButtons[1]);
    await waitFor(() => expect(h.retryFreshEyes).toHaveBeenCalledWith('fe-can'));

    await user.click(screen.getByRole('button', { name: '数据来源 (1)' }));
    expect(await screen.findByText('Report A')).toBeInTheDocument();
    expect(screen.queryByText('web_fetch')).toBeNull();
  });

  it('renders no Chinese text in en-US locale', async () => {
    await i18n.changeLanguage('en-US');
    const user = userEvent.setup();
    wrap(
      <FreshEyesCards
        records={[makeRecord({ fresh_eyes_id: 'fe-en', question_modified: true, reply_text: 'English answer.' })]}
        threadId="thread-1"
        turnIndex={0}
        onCompare={h.sendPrompt}
      />,
    );
    const card = screen.getByTestId('fresh-eyes-card-fe-en');
    expect(card.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    await user.click(screen.getByRole('button', { name: 'View question' }));
    expect(card.textContent).not.toMatch(/[\u4e00-\u9fff]/);
  });
});

describe('MessageBubble integration & refresh recovery', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.listFreshEyes.mockReset().mockResolvedValue([]);
    h.openStream.mockReset().mockResolvedValue({ ended: true, aborted: false, lastEventId: null });
    h.replayThreadHistory.mockReset();
    h.fetchBindings.mockReset().mockResolvedValue({
      bindings: { feishu: { linked: true }, discord: { linked: false }, weixin: { linked: false } },
      weixin_account: null,
    });
  });

  it('issues only one list request for a thread with no independent answers and hides entry button on restricted bubbles', async () => {
    const view = wrap(
      <>
        <ProjectedBubble message={makeAssistantMessage()} turnIndex={0} isTurnTail isTurnLive={false} />
        <ProjectedBubble message={makeAssistantMessage({ id: 'history-assistant-1', turnIndex: 1, runId: 'resp-1' })} turnIndex={1} isTurnTail isTurnLive={false} />
      </>,
    );
    await waitFor(() => expect(h.listFreshEyes).toHaveBeenCalledTimes(1));
    expect(h.listFreshEyes).toHaveBeenCalledWith('thread-1');
    expect((await screen.findAllByTestId('fresh-eyes-trigger')).length).toBeGreaterThanOrEqual(1);
    view.unmount();

    const ro = wrap(<ProjectedBubble message={makeAssistantMessage()} turnIndex={0} isTurnTail isTurnLive={false} readOnly />);
    expect(screen.queryByTestId('fresh-eyes-trigger')).toBeNull();
    ro.unmount();

    const live = wrap(<ProjectedBubble message={makeAssistantMessage({ isStreaming: true, isHistory: false })} turnIndex={0} isTurnTail isTurnLive />);
    expect(screen.queryByTestId('fresh-eyes-trigger')).toBeNull();
    live.unmount();

    const borrowed = wrap(<ProjectedBubble message={makeAssistantMessage()} turnIndex={0} isTurnTail isTurnLive={false} borrowedFrom="other" />);
    expect(screen.queryByTestId('fresh-eyes-trigger')).toBeNull();
    borrowed.unmount();
  });

  it('replays a steered turn so the tail bubble finds its fresh-eyes card and enables Send to…', async () => {
    h.listFreshEyes.mockResolvedValueOnce([
      makeRecord({ fresh_eyes_id: 'fe-steered', parent_response_id: 'resp-steered-0', status: 'completed', reply_text: 'Steered independent answer.' }),
    ]);
    const { rt, read } = buildRuntime();
    h.replayThreadHistory.mockImplementationOnce(async (_tid: string, onEvent: (e: Record<string, unknown>) => void) => {
      onEvent({ event: 'user_message', thread_id: 'thread-1', turn_index: 0, run_id: 'resp-steered-0', content: 'Question' });
      onEvent({ event: 'message_chunk', role: 'assistant', turn_index: 0, content: 'Part 1.' });
      onEvent({ event: 'steering_delivered', turn_index: 0, batch_id: 'b1', messages: [{ content: 'More' }] });
      onEvent({ event: 'message_chunk', role: 'assistant', turn_index: 0, content: 'Part 2.' });
    });

    await loadConversationHistory(rt, makeDeps());
    const assistants = read().filter((m) => m.role === 'assistant') as MessageRecord[];
    const tail = assistants[assistants.length - 1];
    expect(tail.runId).toBe('resp-steered-0');

    wrap(<ProjectedBubble message={tail} turnIndex={0} isTurnTail isTurnLive={false} />);
    expect(await screen.findByText('Steered independent answer.')).toBeInTheDocument();
    const card = screen.getByTestId('fresh-eyes-card-fe-steered');
    const sendButtons = await screen.findAllByRole('button', { name: '发送到…' });
    expect(sendButtons.some((btn) => !card.contains(btn))).toBe(true);
  });

  it('does not show old cards or carry old runId after regenerate or editing an earlier turn', async () => {
    h.listFreshEyes.mockResolvedValue([
      makeRecord({ fresh_eyes_id: 'fe-old', parent_response_id: 'resp-old', parent_turn_index: 0, reply_text: 'Old card' }),
    ]);

    const view = wrap(
      <ProjectedBubble
        message={makeAssistantMessage({ id: 'live-assistant-0', runId: 'resp-new', isHistory: false })}
        turnIndex={0}
        isTurnTail
        isTurnLive={false}
      />,
    );

    await waitFor(() => expect(h.listFreshEyes).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('Old card')).toBeNull();
    expect(screen.getByTestId('fresh-eyes-trigger')).toBeInTheDocument();
    view.unmount();

    // Live bubble without runId has NO button and never falls back to any stale ID
    const noRunId = wrap(
      <ProjectedBubble
        message={makeAssistantMessage({ id: 'live-assistant-0', runId: undefined, isHistory: true })}
        turnIndex={0}
        isTurnTail
        isTurnLive={false}
      />,
    );
    expect(screen.queryByTestId('fresh-eyes-trigger')).toBeNull();
    noRunId.unmount();
  });

  it('recovers persisted cards on reload and labels selection quotes from a card as 独立回答', async () => {
    h.listFreshEyes.mockResolvedValueOnce([
      makeRecord({ fresh_eyes_id: 'fe-reloaded', parent_response_id: 'resp-0', status: 'completed', reply_text: 'Reloaded independent reply.' }),
    ]);

    const RECT = { top: 10, bottom: 24, left: 10, right: 120, width: 110, height: 14 };
    for (const name of ['getClientRects', 'getBoundingClientRect'] as const) {
      if (!(name in Range.prototype)) {
        Object.defineProperty(Range.prototype, name, { configurable: true, writable: true, value: () => undefined });
      }
    }
    vi.spyOn(Range.prototype, 'getClientRects').mockReturnValue([RECT] as unknown as DOMRectList);
    vi.spyOn(Range.prototype, 'getBoundingClientRect').mockReturnValue(RECT as unknown as DOMRect);

    const surfaceRef = createRef<HTMLDivElement>();
    wrap(
      <div ref={surfaceRef}>
        <ProjectedBubble message={makeAssistantMessage()} turnIndex={0} isTurnTail isTurnLive={false} />
        <MessageSelectionQuote surfaceRef={surfaceRef} active agentName="Analyst" onAddContext={vi.fn()} />
      </div>,
    );

    const textEl = await screen.findByText('Reloaded independent reply.');
    expect(textEl).toBeInTheDocument();

    const range = document.createRange();
    range.selectNodeContents(textEl);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
    await act(async () => {
      fireEvent(document, new Event('selectionchange'));
      await new Promise((r) => setTimeout(r, 320));
    });

    expect(await screen.findByText(/独立回答/)).toBeInTheDocument();
  });
});
