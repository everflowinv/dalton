import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Check } from 'lucide-react';
import '@testing-library/jest-dom';
import i18n from '@/i18n';
import type { CapabilityId } from '@/hooks/useCapabilities';
import { queryKeys } from '@/lib/queryKeys';
import type { ForwardReplyResponse } from '@/lib/dalton/forwardReplyApi';
import { DEFAULT_TRANSCRIPT_DISPLAY, TranscriptDisplayContext } from '@/lib/transcriptDisplay';
import { MessageActionsProvider } from '@/pages/ChatAgent/components/messageList/MessageActionsContext';
import { ProjectedBubble } from '@/pages/ChatAgent/components/messageList/__tests__/projected';
import type { MessageRecord } from '@/pages/ChatAgent/components/messageList/types';
import type { BotTurnInfo } from '@/pages/ChatAgent/components/bots/botTurn';
import { loadConversationHistory } from '@/pages/ChatAgent/session/history/replayHistory';
import { buildRuntime, makeDeps } from '@/pages/ChatAgent/session/history/__tests__/replayHarness';
import { ForwardReplyAction } from '../ForwardReplyAction';

const h = vi.hoisted(() => ({
  capabilities: new Set<CapabilityId>(['channel_gateway', 'channel_feishu', 'channel_discord', 'channel_weixin']),
  isInternal: true,
  bindings: null as Record<string, unknown> | null,
  fetchBindings: vi.fn(),
  forwardReply: vi.fn(),
  toast: vi.fn(),
  replayThreadHistory: vi.fn(),
}));

vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: null }) }));
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'dark' }) }));
vi.mock('@/hooks/useFeatures', () => ({ useFeatureEnabled: () => false }));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    isAdmin: false,
    isInternal: h.isInternal,
    isExternal: !h.isInternal,
    tier: h.isInternal ? 'internal' : 'external',
    status: 'ready',
  }),
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilities: h.capabilities,
    hasCapability: (req: CapabilityId | readonly CapabilityId[] | null | undefined) => {
      if (!req) return true;
      if (typeof req === 'string') return h.capabilities.has(req);
      return req.some((cap) => h.capabilities.has(cap));
    },
  }),
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonChannelBindings: () => h.fetchBindings(),
}));

vi.mock('@/lib/dalton/forwardReplyApi', () => ({
  forwardReply: (body: unknown) => h.forwardReply(body),
}));

vi.mock('@/components/ui/use-toast', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/ui/use-toast')>();
  return {
    ...actual,
    toast: (opts: unknown) => h.toast(opts),
  };
});

vi.mock('@/pages/ChatAgent/utils/api', () => ({
  replayThreadHistory: (threadId: string, onEvent: (e: Record<string, unknown>) => void) =>
    h.replayThreadHistory(threadId, onEvent),
}));

function makeQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
}

function makeBindings(overrides: Record<string, unknown> = {}) {
  return {
    user_id: 'u-1',
    user_tier: h.isInternal ? 'internal' : 'external',
    home_workspace_id: 'ws-home',
    bindings: {
      feishu: {
        linked: true,
        platform: 'feishu',
        platform_user_id: 'ou_123',
        platform_username: 'Alice',
        updated_at: null,
      },
      discord: {
        linked: false,
        platform: 'discord',
        platform_user_id: null,
        platform_username: null,
        updated_at: null,
      },
      weixin: {
        linked: false,
        platform: 'weixin',
        platform_user_id: null,
        platform_username: null,
        updated_at: null,
        has_usable_context_token: false,
      },
    },
    identities: {},
    settings: { version: '1', apps: {} },
    chat_bindings: [],
    weixin_account: null,
    ...overrides,
  };
}

function renderAction(
  props: Partial<React.ComponentProps<typeof ForwardReplyAction>> = {},
  client = makeQueryClient(),
) {
  const utils = render(
    <QueryClientProvider client={client}>
      <ForwardReplyAction
        threadId="thread-1"
        responseId="run-0"
        buttonClassName="tap-target"
        iconClassName="h-3.5 w-3.5"
        iconStyle={{ color: 'var(--color-text-tertiary)' }}
        doneIcon={<Check className="h-3.5 w-3.5" />}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { ...utils, client };
}

function makeAssistantMessage(overrides: Partial<Record<string, unknown>> = {}): MessageRecord {
  return {
    id: 'history-assistant-0',
    role: 'assistant',
    content: 'Here is the analysis.',
    contentType: 'text',
    turnIndex: 0,
    runId: 'run-0',
    isHistory: true,
    isStreaming: false,
    timestamp: new Date('2026-12-20T00:00:00Z'),
    contentSegments: [{ type: 'text', content: 'Here is the analysis.', order: 0 }],
    reasoningProcesses: {},
    toolCallProcesses: {},
    ...overrides,
  } as MessageRecord;
}

describe('ForwardReplyAction', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.capabilities = new Set<CapabilityId>([
      'channel_gateway',
      'channel_feishu',
      'channel_discord',
      'channel_weixin',
    ]);
    h.isInternal = true;
    h.bindings = makeBindings();
    h.fetchBindings.mockReset().mockImplementation(async () => h.bindings);
    h.forwardReply.mockReset().mockResolvedValue({ status: 'sent', code: null } satisfies ForwardReplyResponse);
    h.toast.mockReset();
    h.replayThreadHistory.mockReset();
  });

  it('① renders nothing when no channel is bound', async () => {
    h.bindings = makeBindings({
      bindings: {
        feishu: { linked: false, platform: 'feishu', platform_user_id: null, platform_username: null, updated_at: null },
        discord: { linked: false, platform: 'discord', platform_user_id: null, platform_username: null, updated_at: null },
        weixin: { linked: false, platform: 'weixin', platform_user_id: null, platform_username: null, updated_at: null },
      },
      weixin_account: null,
    });
    renderAction();
    await waitFor(() => expect(h.fetchBindings).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
  });

  it('② opens a single plain-text menu item when only Feishu is enabled and linked', async () => {
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu']);
    const user = userEvent.setup();
    renderAction();

    const trigger = await screen.findByRole('button', { name: '发送到…' });
    await user.click(trigger);

    expect(h.forwardReply).not.toHaveBeenCalled();
    const items = await screen.findAllByRole('menuitem');
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent('飞书私聊');
    expect(items[0].querySelector('svg')).toBeNull();
  });

  it('③ hides expired/disabled WeChat and disables usable WeChat lacking context token', async () => {
    h.bindings = makeBindings({
      bindings: {
        feishu: { linked: false, platform: 'feishu', platform_user_id: null, platform_username: null, updated_at: null },
        discord: { linked: false, platform: 'discord', platform_user_id: null, platform_username: null, updated_at: null },
        weixin: {
          linked: true,
          platform: 'weixin',
          platform_user_id: 'wx_1',
          platform_username: 'Bob',
          updated_at: null,
          has_usable_context_token: true,
        },
      },
      weixin_account: {
        linked: true,
        platform: 'weixin',
        status: 'expired',
        channel_enabled: true,
        member_allowed: true,
        deny_reason: null,
        account_id: 'acc-1',
        platform_user_id: 'wx_1',
        masked_ilink_user_id: 'wx***1',
        platform_username: 'Bob',
        ilink_username: 'Bob',
        active_push_ready: false,
        last_inbound_at: null,
        updated_at: null,
      },
    });
    const first = renderAction();
    await waitFor(() => expect(h.fetchBindings).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    first.unmount();

    h.bindings = makeBindings({
      bindings: {
        feishu: { linked: false, platform: 'feishu', platform_user_id: null, platform_username: null, updated_at: null },
        discord: { linked: false, platform: 'discord', platform_user_id: null, platform_username: null, updated_at: null },
        weixin: {
          linked: true,
          platform: 'weixin',
          platform_user_id: 'wx_1',
          platform_username: 'Bob',
          updated_at: null,
          has_usable_context_token: true,
        },
      },
      weixin_account: {
        linked: true,
        platform: 'weixin',
        status: 'active',
        channel_enabled: false,
        member_allowed: true,
        deny_reason: null,
        account_id: 'acc-1',
        platform_user_id: 'wx_1',
        masked_ilink_user_id: 'wx***1',
        platform_username: 'Bob',
        ilink_username: 'Bob',
        active_push_ready: true,
        last_inbound_at: null,
        updated_at: null,
      },
    });
    const second = renderAction();
    await waitFor(() => expect(h.fetchBindings).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    second.unmount();

    h.bindings = makeBindings({
      bindings: {
        feishu: { linked: false, platform: 'feishu', platform_user_id: null, platform_username: null, updated_at: null },
        discord: { linked: false, platform: 'discord', platform_user_id: null, platform_username: null, updated_at: null },
        weixin: {
          linked: true,
          platform: 'weixin',
          platform_user_id: 'wx_1',
          platform_username: 'Bob',
          updated_at: null,
          has_usable_context_token: false,
        },
      },
      weixin_account: {
        linked: true,
        platform: 'weixin',
        status: 'active',
        channel_enabled: true,
        member_allowed: true,
        deny_reason: null,
        account_id: 'acc-1',
        platform_user_id: 'wx_1',
        masked_ilink_user_id: 'wx***1',
        platform_username: 'Bob',
        ilink_username: 'Bob',
        active_push_ready: false,
        last_inbound_at: null,
        updated_at: null,
      },
    });
    const user = userEvent.setup();
    renderAction();
    const trigger = await screen.findByRole('button', { name: '发送到…' });
    await user.click(trigger);

    const item = await screen.findByRole('menuitem');
    expect(item).toHaveAttribute('data-disabled');
    expect(item).toHaveTextContent('微信');
    expect(item).toHaveTextContent('先在微信给机器人发一条消息');
  });

  it('④ sends the exact request payload and shows success toast on sent', async () => {
    const user = userEvent.setup();
    renderAction();

    await user.click(await screen.findByRole('button', { name: '发送到…' }));
    await user.click(await screen.findByRole('menuitem', { name: '飞书私聊' }));

    await waitFor(() => expect(h.forwardReply).toHaveBeenCalledTimes(1));
    const call = h.forwardReply.mock.calls[0][0] as Record<string, unknown>;
    expect(Object.keys(call).sort()).toEqual(['platform', 'request_id', 'response_id', 'thread_id']);
    expect(call.thread_id).toBe('thread-1');
    expect(call.response_id).toBe('run-0');
    expect(call.platform).toBe('feishu');
    expect(typeof call.request_id).toBe('string');
    expect((call.request_id as string).length).toBeGreaterThan(0);

    await waitFor(() => expect(h.toast).toHaveBeenCalledWith({ title: '已发送到飞书私聊' }));
  });

  it.each<[ForwardReplyResponse, Record<string, unknown>, boolean]>([
    [{ status: 'partial', code: null }, { title: '已发送部分内容，请到渠道里查看' }, false],
    [{ status: 'unknown', code: null }, { title: '发送结果未确认，请到飞书里看一下，先不要重复发送' }, false],
    [{ status: 'failed', code: 'reply_replaced' }, { variant: 'destructive', title: '这条回复已被重新生成，请刷新后再发送' }, false],
    [{ status: 'failed', code: 'nothing_to_forward' }, { variant: 'destructive', title: '这条回复没有可发送的文字' }, false],
    [{ status: 'failed', code: 'agent_messages_off' }, { variant: 'destructive', title: '你在渠道设置里关闭了主动消息' }, false],
    [{ status: 'failed', code: 'dm_not_allowed' }, { variant: 'destructive', title: '渠道设置不允许发到私聊' }, false],
    [{ status: 'failed', code: 'weixin_context_token_stale' }, { variant: 'destructive', title: '微信需要你先给机器人发一条消息' }, true],
    [{ status: 'failed', code: 'not_linked' }, { variant: 'destructive', title: '还没有绑定这个渠道' }, true],
    [{ status: 'failed', code: 'colleague_outbound_blocked' }, { variant: 'destructive', title: '这条回复包含受保护的数据，不能发到外部渠道' }, false],
    [{ status: 'failed', code: 'personal_integration_outbound_blocked' }, { variant: 'destructive', title: '这条回复包含受保护的数据，不能发到外部渠道' }, false],
    [{ status: 'failed', code: 'some_future_code' }, { variant: 'destructive', title: '渠道暂时不可用，请稍后再试' }, false],
  ])('⑤ maps %o to expected toast (invalidateBindings=%s)', async (response, expectedToast, shouldInvalidate) => {
    h.forwardReply.mockResolvedValueOnce(response);
    const client = makeQueryClient();
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries');
    const user = userEvent.setup();
    renderAction({}, client);

    await user.click(await screen.findByRole('button', { name: '发送到…' }));
    await user.click(await screen.findByRole('menuitem', { name: '飞书私聊' }));

    await waitFor(() => expect(h.toast).toHaveBeenCalledWith(expectedToast));
    if (shouldInvalidate) {
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.dalton.channelBindings() });
    } else {
      expect(invalidateSpy).not.toHaveBeenCalled();
    }
  });

  it('⑤ shows generic error toast on network error', async () => {
    h.forwardReply.mockRejectedValueOnce(new Error('Network Error'));
    const user = userEvent.setup();
    renderAction();

    await user.click(await screen.findByRole('button', { name: '发送到…' }));
    await user.click(await screen.findByRole('menuitem', { name: '飞书私聊' }));

    await waitFor(() =>
      expect(h.toast).toHaveBeenCalledWith({
        variant: 'destructive',
        title: '渠道暂时不可用，请稍后再试',
      }),
    );
  });

  it('⑦ renders no Chinese text in English locale', async () => {
    await i18n.changeLanguage('en-US');
    h.bindings = makeBindings({
      bindings: {
        feishu: { linked: true, platform: 'feishu', platform_user_id: 'ou_1', platform_username: 'A', updated_at: null },
        discord: { linked: true, platform: 'discord', platform_user_id: '123', platform_username: 'A', updated_at: null },
        weixin: {
          linked: true,
          platform: 'weixin',
          platform_user_id: 'wx_1',
          platform_username: 'A',
          updated_at: null,
          has_usable_context_token: false,
        },
      },
      weixin_account: {
        linked: true,
        platform: 'weixin',
        status: 'active',
        channel_enabled: true,
        member_allowed: true,
        deny_reason: null,
        account_id: 'acc-1',
        platform_user_id: 'wx_1',
        masked_ilink_user_id: 'wx***1',
        platform_username: 'A',
        ilink_username: 'A',
        active_push_ready: false,
        last_inbound_at: null,
        updated_at: null,
      },
    });
    const user = userEvent.setup();
    renderAction();

    const trigger = await screen.findByRole('button', { name: 'Send to…' });
    await user.click(trigger);
    const items = await screen.findAllByRole('menuitem');
    for (const item of items) {
      expect(item.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    }

    await user.click(screen.getByRole('menuitem', { name: 'Feishu DM' }));
    await waitFor(() => expect(h.toast).toHaveBeenCalledTimes(1));
    expect(String(h.toast.mock.calls[0][0].title)).not.toMatch(/[\u4e00-\u9fff]/);
  });

  it('shows the button normally for external members with a binding', async () => {
    h.isInternal = false;
    renderAction();
    expect(await screen.findByRole('button', { name: '发送到…' })).toBeInTheDocument();
  });
});

describe('ForwardReply integration with replay and MessageBubble', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu']);
    h.isInternal = true;
    h.bindings = makeBindings();
    h.fetchBindings.mockReset().mockImplementation(async () => h.bindings);
    h.forwardReply.mockReset().mockResolvedValue({ status: 'sent', code: null });
    h.toast.mockReset();
    h.replayThreadHistory.mockReset();
  });

  function renderBubble(
    message: MessageRecord,
    opts: Partial<React.ComponentProps<typeof ProjectedBubble>> & { bot?: boolean } = {},
  ) {
    const { bot = false, ...bubbleProps } = opts;
    const client = makeQueryClient();
    return render(
      <QueryClientProvider client={client}>
        <MessageActionsProvider actions={{ reportThreadId: 'thread-1' }}>
          <TranscriptDisplayContext
            value={bot ? { ...DEFAULT_TRANSCRIPT_DISPLAY, bot: { sendsMessages: true, name: 'Kit' } } : DEFAULT_TRANSCRIPT_DISPLAY}
          >
            <ProjectedBubble
              message={message}
              turnIndex={0}
              isTurnTail
              isTurnLive={false}
              {...bubbleProps}
            />
          </TranscriptDisplayContext>
        </MessageActionsProvider>
      </QueryClientProvider>,
    );
  }

  it('shows the button with the replayed run_id after replay and keeps the actions row open while menu opens', async () => {
    const { rt, read } = buildRuntime();
    h.replayThreadHistory.mockImplementationOnce(async (_tid: string, onEvent: (e: Record<string, unknown>) => void) => {
      onEvent({ event: 'user_message', thread_id: 'thread-1', turn_index: 0, run_id: 'run-replayed-0', content: 'Hi' });
      onEvent({ event: 'message_chunk', role: 'assistant', turn_index: 0, content: 'Hello back.' });
    });

    await loadConversationHistory(rt, makeDeps());
    const assistant = read().find((m) => m.role === 'assistant') as MessageRecord;
    expect(assistant.id).toBe('history-assistant-0');
    expect(assistant.runId).toBe('run-replayed-0');

    const user = userEvent.setup();
    renderBubble(assistant);
    const trigger = await screen.findByRole('button', { name: '发送到…' });
    const row = trigger.parentElement as HTMLElement;
    expect(row.className).toContain('has-[[data-state=open]]:opacity-100');

    await user.click(trigger);
    await user.click(await screen.findByRole('menuitem', { name: '飞书私聊' }));
    await waitFor(() =>
      expect(h.forwardReply).toHaveBeenCalledWith(
        expect.objectContaining({ thread_id: 'thread-1', response_id: 'run-replayed-0', platform: 'feishu' }),
      ),
    );
  });

  it('inherits runId onto history-assistant-steering continuation bubbles during replay', async () => {
    const { rt, read } = buildRuntime();
    h.replayThreadHistory.mockImplementationOnce(async (_tid: string, onEvent: (e: Record<string, unknown>) => void) => {
      onEvent({ event: 'user_message', thread_id: 'thread-1', turn_index: 0, run_id: 'run-steered-0', content: 'Hi' });
      onEvent({ event: 'message_chunk', role: 'assistant', turn_index: 0, content: 'Part 1.' });
      onEvent({
        event: 'steering_delivered',
        turn_index: 0,
        batch_id: 'b1',
        messages: [{ content: 'Follow up' }],
      });
      onEvent({ event: 'message_chunk', role: 'assistant', turn_index: 0, content: 'Part 2.' });
    });

    await loadConversationHistory(rt, makeDeps());
    const assistants = read().filter((m) => m.role === 'assistant') as MessageRecord[];
    expect(assistants.length).toBeGreaterThanOrEqual(2);
    const tail = assistants[assistants.length - 1];
    expect(tail.id).toContain('history-assistant-steering-');
    expect(tail.runId).toBe('run-steered-0');

    const user = userEvent.setup();
    renderBubble(tail);
    const trigger = await screen.findByRole('button', { name: '发送到…' });
    await user.click(trigger);
    await user.click(await screen.findByRole('menuitem', { name: '飞书私聊' }));
    await waitFor(() =>
      expect(h.forwardReply).toHaveBeenCalledWith(
        expect.objectContaining({ thread_id: 'thread-1', response_id: 'run-steered-0', platform: 'feishu' }),
      ),
    );
  });

  it('hides the button when replay sees a running turn without run_id', async () => {
    const { rt, read } = buildRuntime();
    h.replayThreadHistory.mockImplementationOnce(async (_tid: string, onEvent: (e: Record<string, unknown>) => void) => {
      onEvent({ event: 'user_message', thread_id: 'thread-1', turn_index: 0, content: 'Still running' });
    });

    await loadConversationHistory(rt, makeDeps());
    const assistant = read().find((m) => m.role === 'assistant') as MessageRecord;
    expect(assistant.runId).toBeUndefined();
    renderBubble(assistant);
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
  });

  it('hides the button on bubbles without runId, borrowed, empty-error, and unloaded bubbles; shows on bubbles carrying runId', async () => {
    // Bubble without runId (no stale thread map fallback)
    const noRunId = renderBubble(makeAssistantMessage({ id: 'live-assistant-0', runId: undefined, isHistory: false }));
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    noRunId.unmount();

    // Regenerated bubble carrying its own new runId is immediately actionable
    const regenerated = renderBubble(makeAssistantMessage({ id: 'assistant-regen-123', runId: 'run-regen-123', isHistory: true }));
    expect(await screen.findByRole('button', { name: '发送到…' })).toBeInTheDocument();
    regenerated.unmount();

    // Regenerated bubble without a runId does NOT fall back to any stale ID
    const regeneratedNoRunId = renderBubble(makeAssistantMessage({ id: 'assistant-regen-456', runId: undefined, isHistory: true }));
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    regeneratedNoRunId.unmount();

    // Borrowed turn from a fork
    const borrowed = renderBubble(makeAssistantMessage(), { borrowedFrom: 'origin-thread' });
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    borrowed.unmount();

    // Error without body
    const emptyError = renderBubble(
      makeAssistantMessage({ content: '', contentSegments: [], error: 'boom' }),
    );
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    emptyError.unmount();

    // Unloaded bubble
    const unloaded = renderBubble(makeAssistantMessage({ unloaded: true }));
    expect(screen.queryByRole('button', { name: '发送到…' })).toBeNull();
    unloaded.unmount();
  });

  it('shows the button on a bot conversation history reply and for external members', async () => {
    h.isInternal = false;
    const botTurn = {
      turnIndex: 0,
      live: false,
      ended: true,
      steps: [],
      working: false,
      said: 'Bot reply',
      posted: true,
    } as unknown as BotTurnInfo;
    renderBubble(makeAssistantMessage({ runId: 'run-bot-0' }), { bot: true, botTurn });
    expect(await screen.findByRole('button', { name: '发送到…' })).toBeInTheDocument();
  });

  it('keeps the bot action row visible on touch devices and when picking a channel', async () => {
    let resolveSend!: (res: ForwardReplyResponse) => void;
    h.forwardReply.mockReturnValueOnce(
      new Promise<ForwardReplyResponse>((resolve) => {
        resolveSend = resolve;
      }),
    );

    const botTurn = {
      turnIndex: 0,
      live: false,
      ended: true,
      steps: [],
      working: false,
      said: 'Bot reply',
      posted: true,
    } as unknown as BotTurnInfo;
    const { container } = renderBubble(makeAssistantMessage({ runId: 'run-touch-0' }), { bot: true, botTurn });
    const trigger = await screen.findByRole('button', { name: '发送到…' });
    const row = trigger.parentElement as HTMLElement;
    const touchTarget = container.querySelector('.w-full.min-w-0') as HTMLElement;
    expect(row.className).toContain('opacity-0');
    expect(row.className).toContain('[@media(pointer:coarse)]:opacity-100');

    // Long press reveals the action row on touch.
    fireEvent.pointerDown(touchTarget, { pointerType: 'touch', clientX: 10, clientY: 10 });
    await waitFor(() => expect(row.className).not.toContain('opacity-0'), { timeout: 1500 });
    fireEvent.pointerUp(touchTarget, { pointerType: 'touch' });

    const user = userEvent.setup();
    await user.click(trigger);
    const item = await screen.findByRole('menuitem', { name: '飞书私聊' });

    // Simulate a touch tap on the portaled menu item.
    fireEvent.pointerDown(item, { pointerType: 'touch' });
    fireEvent.pointerUp(item, { pointerType: 'touch' });
    fireEvent.click(item);

    await waitFor(() => expect(trigger).toHaveAttribute('aria-busy', 'true'));
    expect(row.className).not.toContain('opacity-0');

    resolveSend({ status: 'sent', code: null });
    await waitFor(() => expect(trigger).not.toHaveAttribute('aria-busy'));
    expect(row.className).not.toContain('opacity-0');
  });
});
