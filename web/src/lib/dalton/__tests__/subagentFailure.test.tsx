import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, renderHook, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import i18n from '@/i18n';
import { queryKeys } from '@/lib/queryKeys';
import { CREDIT_STOP_ERROR_TYPE } from '@/types/sse';
import type { SubagentTaskRecord } from '@/types/chat';
import SubagentStatusBar from '@/pages/ChatAgent/components/SubagentStatusBar';
import { SubagentRun, type SubagentRunMember } from '@/pages/ChatAgent/components/messageList/SubagentRun';
import { SubagentTelemetryContext } from '@/pages/ChatAgent/components/SubagentTelemetryContext';
import { useSubagentTabs } from '@/pages/ChatAgent/components/chatView/useSubagentTabs';
import { WorkspaceProvider } from '@/pages/ChatAgent/contexts/WorkspaceContext';
import { useCardState } from '@/pages/ChatAgent/hooks/useCardState';
import {
  createStreamEventProcessor,
  type StreamRouterDeps,
} from '@/pages/ChatAgent/session/stream/processStreamEvent';
import type { StreamRuntime } from '@/pages/ChatAgent/session/runtime';
import { createSubagentHistoryStore } from '@/pages/ChatAgent/session/subagents/historyStore';
import { projectSubagentHistory } from '@/pages/ChatAgent/session/subagents/projectHistory';
import {
  resolveSubagentTelemetry,
  type SubagentTelemetry,
} from '@/pages/ChatAgent/session/subagents/resolveSubagentTelemetry';
import { foldTaskArtifact } from '@/pages/ChatAgent/session/subagents/taskArtifactHistory';
import { putTaskRun, runsOfTask, taskRunFromWire, type TaskRun, type TaskRunIndex } from '@/pages/ChatAgent/session/subagents/taskRuns';
import type { SSEEvent, StreamProcessorRefs, SubagentHistoryData, TaskRefs } from '@/pages/ChatAgent/session/types';
import * as chatApi from '@/pages/ChatAgent/utils/api';
import { renderSubagentErrorBanner, subagentRowFailureText } from '../subagentFailure';
import { recordSubagentErrorEvent, resolveSubagentFailureReason, withCurrentRunError } from '../subagentFailureFrame';

vi.mock('@/pages/ChatAgent/components/Markdown', () => ({
  default: ({ content }: { content: string }) => <span>{content}</span>,
}));

const NOW = Date.UTC(2026, 11, 19, 10, 0, 0);
const RESET_ISO = '2026-12-19T12:30:00+00:00';
const ZERO = { input: 0, output: 0, total: 0 };

const RATE_LIMIT_OWN_KEY_FRAME: Record<string, unknown> = {
  error: 'Error code: 429 - rate_limit_error: Too many requests',
  message: 'An error occurred during processing',
  error_kind: 'upstream',
  status_code: 429,
  payer: 'own_key',
  account: 'OpenAI',
  reason: 'rate_limited',
  hints: ['rate_limited', 'try_another_model'],
  model: 'gpt-test-model',
};

const RATE_LIMIT_CREDITS_FRAME: Record<string, unknown> = {
  error: 'Raw secret vendor error body should stay hidden on credits',
  message: 'An error occurred during processing',
  error_kind: 'upstream',
  status_code: 429,
  payer: 'credits',
  reason: 'rate_limited',
  hints: ['try_another_model', 'retry_later', 'new_thread'],
  model: 'gpt-test-model',
};

const OUT_OF_CREDIT_FRAME: Record<string, unknown> = {
  error: 'Error code: 402 - insufficient credits',
  message: 'An error occurred during processing',
  error_kind: 'upstream',
  status_code: 402,
  payer: 'own_key',
  account: 'OpenRouter',
  reason: 'out_of_credit',
  hints: ['provider_balance', 'try_another_model'],
  model: 'gpt-test-model',
};

const PLAN_LIMIT_WITH_UNTIL_FRAME: Record<string, unknown> = {
  error: 'The usage limit has been reached',
  message: 'An error occurred during processing',
  error_kind: 'upstream',
  status_code: 429,
  payer: 'subscription',
  account: 'ChatGPT',
  reason: 'plan_limit',
  plan_limit: {
    plan: 'ChatGPT Plus',
    window: 'five_hour',
    until: RESET_ISO,
  },
  hints: ['try_another_model'],
  model: 'codex-test-model',
};

const PLAN_LIMIT_NULL_UNTIL_FRAME: Record<string, unknown> = {
  error: 'Individual quota reached.',
  message: 'An error occurred during processing',
  error_kind: 'upstream',
  status_code: 429,
  payer: 'subscription',
  account: 'Google Antigravity',
  reason: 'plan_limit',
  plan_limit: {
    plan: 'Google Antigravity',
    window: null,
    until: null,
  },
  hints: ['try_another_model'],
  model: 'ag-test-model',
};

const INTERNAL_CLI_FRAME: Record<string, unknown> = {
  error: 'Claude exited with no result.',
  message: 'An error occurred during processing',
  error_kind: 'internal',
};

function makeQueryClient(): QueryClient {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  qc.setQueryData(queryKeys.user.me(), { timezone: 'UTC' });
  qc.setQueryData(queryKeys.models.all, {
    model_metadata: {
      'gpt-test-model': { display_name: 'Test Model', provider: 'openai' },
    },
  });
  return qc;
}

function Providers({ children, qc }: { children: React.ReactNode; qc?: QueryClient }) {
  const client = qc ?? makeQueryClient();
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <WorkspaceProvider workspaceId="ws-1" downloadFile={null}>
          {children}
        </WorkspaceProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

function makeMember(
  id: string,
  status: string,
  extra: Partial<SubagentTaskRecord> = {},
): SubagentRunMember {
  return {
    subagentId: id,
    task: {
      subagentId: id,
      description: 'Analyze quarterly filings',
      prompt: 'Analyze quarterly filings',
      type: 'research',
      action: 'init',
      status,
      ...extra,
    },
  };
}

function renderSubagentRow(
  member: SubagentRunMember,
  telemetry: Partial<SubagentTelemetry>,
  qc?: QueryClient,
) {
  const full: SubagentTelemetry = { toolCalls: 0, tokenUsage: ZERO, ...telemetry };
  return render(
    <Providers qc={qc}>
      <SubagentTelemetryContext.Provider
        value={{ resolve: () => full, followsRuns: true }}
      >
        <SubagentRun members={[member]} />
      </SubagentTelemetryContext.Provider>
    </Providers>,
  );
}

const baseAgent = {
  name: 'Task-k7Xm2p',
  type: 'research',
  description: 'Analyze quarterly filings',
  messages: [],
};

function makeStreamProcessor(
  subagentHistory: ReturnType<typeof createSubagentHistoryStore>,
  cardUpdates: Array<{ id: string; patch: Record<string, unknown> }>,
) {
  const refs: StreamProcessorRefs = {
    contentOrderCounterRef: { current: 0 },
    currentReasoningIdRef: { current: null },
    currentToolCallIdRef: { current: null },
    subagentStateRefs: {},
  };
  const rt = {
    threadIdRef: { current: 'thread-1' },
    workspaceId: 'ws-1',
    t: (k: string, o?: Record<string, unknown>) => i18n.t(k, o),
    setMessages: () => {},
    queueMessages: () => {},
    flushMessages: () => {},
    subagentHistory,
    subagentStateRefsRef: { current: {} },
    subagentTokenUsageRef: { current: {} },
    terminalTaskOutcomesRef: { current: new Map() },
    updateSubagentCard: (id: string, patch: Record<string, unknown>) => {
      cardUpdates.push({ id, patch });
    },
    setThreadModels: () => {},
    setTokenUsage: () => {},
    setFallbackSuggestion: () => {},
    setIsCompacting: () => {},
    setMessageError: () => {},
    setInterrupted: () => {},
    onTaskInterrupt: () => {},
    onPlanBilled: () => {},
    setPendingUserSteers: () => {},
    setTurnHold: () => {},
    setLastActiveModel: () => {},
  } as unknown as StreamRuntime;
  const deps = {
    applyFallbackSuggestion: () => {},
    applyModelStatus: () => {},
    clearModelStatus: () => {},
    insertNotification: () => {},
    releaseStreamOwnership: () => {},
    attachSubagentMux: () => {},
    setMarketWatch: () => {},
    refreshMarketWatch: () => {},
    refreshWakeups: () => {},
    refreshCommands: () => {},
    refreshWorkspaceFolder: null,
    armReportBack: () => {},
    refreshWorkspaces: () => {},
    refreshClaudeCode: () => {},
    refreshClaudeCodePlan: () => {},
  } as unknown as StreamRouterDeps;
  return createStreamEventProcessor(
    rt,
    deps,
    'asst-1',
    refs,
    (ev) => (typeof ev.agent === 'string' && ev.agent.startsWith('task:') ? ev.agent : null),
  );
}

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  await i18n.changeLanguage('en-US');
});

afterEach(async () => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  await i18n.changeLanguage('en-US');
});

describe('subagentFailure — bilingual rendering (en-US & zh-CN)', () => {
  it('renders 429 rate-limit, 402 out-of-credit, plan_limit (with/without until), credits, and internal frames in en-US without Chinese', () => {
    const qc = makeQueryClient();

    // 1. 429 own_key: inline row shows headline only (no hints); status bar renders ErrorBanner
    const row429 = renderSubagentRow(
      makeMember('m-429', 'error'),
      { stopReason: String(RATE_LIMIT_OWN_KEY_FRAME.error), errorFrame: RATE_LIMIT_OWN_KEY_FRAME },
      qc,
    );
    const detail429 = screen.getByTestId('subagent-row-detail').textContent ?? '';
    expect(detail429).toContain('Test Model');
    expect(detail429).toContain('429');
    expect(detail429).not.toMatch(/[\u4e00-\u9fff]/);
    // Inline row must NOT append hints list
    expect(detail429).not.toContain(i18n.t('chatView:chat.errorHintRateLimited'));
    row429.unmount();

    const bar429 = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: String(RATE_LIMIT_OWN_KEY_FRAME.error),
            errorFrame: RATE_LIMIT_OWN_KEY_FRAME,
          }}
        />
      </Providers>,
    );
    expect(bar429.container.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    expect(screen.getByText(/Test Model/)).toBeInTheDocument();
    expect(screen.getByText(i18n.t('chatView:chat.errorSourceOwnKeyNamed', { account: 'OpenAI' }))).toBeInTheDocument();
    expect(screen.getByText(String(RATE_LIMIT_OWN_KEY_FRAME.error))).toBeInTheDocument();
    expect(screen.getByText(i18n.t('chatView:chat.errorHintRateLimited'))).toBeInTheDocument();
    bar429.unmount();

    // 2. 429 credits payer: ErrorBanner hides vendor raw error and shows platform generic copy
    const barCredits = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: String(RATE_LIMIT_CREDITS_FRAME.error),
            errorFrame: RATE_LIMIT_CREDITS_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.errorPlatformDetail'))).toBeInTheDocument();
    expect(screen.queryByText(/Raw secret vendor error body/)).toBeNull();
    barCredits.unmount();

    // 3. 402 out-of-credit own_key
    const bar402 = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: String(OUT_OF_CREDIT_FRAME.error),
            errorFrame: OUT_OF_CREDIT_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.errorHintProviderBalance'))).toBeInTheDocument();
    expect(screen.getByText(i18n.t('chatView:chat.errorSourceOwnKeyNamed', { account: 'OpenRouter' }))).toBeInTheDocument();
    bar402.unmount();

    // 4. Subscription plan_limit with fixed until -> inline shows planStopCopy.text, bar renders PlanStopRow
    const rowPlan = renderSubagentRow(
      makeMember('m-plan', 'error'),
      { stopReason: 'limit', errorFrame: PLAN_LIMIT_WITH_UNTIL_FRAME },
      qc,
    );
    const planDetail = screen.getByTestId('subagent-row-detail').textContent ?? '';
    expect(planDetail).toContain('ChatGPT Plus');
    expect(planDetail).toContain('12:30');
    expect(planDetail).not.toMatch(/[\u4e00-\u9fff]/);
    rowPlan.unmount();

    const barPlan = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: 'limit',
            errorFrame: PLAN_LIMIT_WITH_UNTIL_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.planLimitTitle', { plan: 'ChatGPT Plus' }))).toBeInTheDocument();
    expect(screen.getByText(/12:30/)).toBeInTheDocument();
    barPlan.unmount();

    // 5. Subscription plan_limit with until: null -> renders planLimitUnknown with no reset time
    const rowNullUntil = renderSubagentRow(
      makeMember('m-null-until', 'error'),
      { stopReason: 'quota', errorFrame: PLAN_LIMIT_NULL_UNTIL_FRAME },
      qc,
    );
    expect(screen.getByTestId('subagent-row-detail').textContent).toContain(
      i18n.t('chatView:chat.planLimitUnknown', { plan: 'Google Antigravity' }),
    );
    rowNullUntil.unmount();

    const barNullUntil = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: 'quota',
            errorFrame: PLAN_LIMIT_NULL_UNTIL_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.planLimitUnknown', { plan: 'Google Antigravity' }))).toBeInTheDocument();
    barNullUntil.unmount();

    // 6. ClaudeTurnFailed(no_result) -> error_kind: internal renders upstream generic internal banner
    const barInternal = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: String(INTERNAL_CLI_FRAME.error),
            errorFrame: INTERNAL_CLI_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.errorInternalHeadline'))).toBeInTheDocument();
    barInternal.unmount();
  });

  it('switches copy to zh-CN for the exact same error_frame payloads', async () => {
    await i18n.changeLanguage('zh-CN');
    const qc = makeQueryClient();

    const row429 = renderSubagentRow(
      makeMember('m-zh-429', 'error'),
      { stopReason: String(RATE_LIMIT_OWN_KEY_FRAME.error), errorFrame: RATE_LIMIT_OWN_KEY_FRAME },
      qc,
    );
    expect(screen.getByTestId('subagent-row-detail').textContent).toBe(
      i18n.t('chatView:chat.errorUpstreamHeadlineModelStatus', { model: 'Test Model', status: 429 }),
    );
    row429.unmount();

    const barPlan = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: 'limit',
            errorFrame: PLAN_LIMIT_WITH_UNTIL_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.planLimitTitle', { plan: 'ChatGPT Plus' }))).toBeInTheDocument();
    expect(barPlan.container.textContent).toContain('ChatGPT Plus');
    expect(barPlan.container.textContent).toContain('12:30');
    barPlan.unmount();

    const bar429 = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: String(RATE_LIMIT_OWN_KEY_FRAME.error),
            errorFrame: RATE_LIMIT_OWN_KEY_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.getByText(i18n.t('chatView:chat.errorHintRateLimited'))).toBeInTheDocument();
    bar429.unmount();
  });
});

describe('subagentFailure — three entrances produce identical rendering (live SSE / replay / /status)', () => {
  it('renders identical SubagentRun and SubagentStatusBar output across live SSE, replay, and /status', async () => {
    const qc = makeQueryClient();
    const frame = PLAN_LIMIT_WITH_UNTIL_FRAME;
    const rawError = String(frame.error);

    // --- Entrance 1: live SSE subagent `error` event via processStreamEvent ---
    const subagentHistory = createSubagentHistoryStore();
    const cardUpdates: Array<{ id: string; patch: Record<string, unknown> }> = [];
    const processEvent = makeStreamProcessor(subagentHistory, cardUpdates);

    processEvent({
      event: 'error',
      agent: 'task:k7Xm2p',
      message: rawError,
      error_type: 'RateLimitError',
      error_frame: frame,
    } as SSEEvent);

    expect(cardUpdates).toHaveLength(1);
    const livePatch = cardUpdates[0].patch;
    expect(livePatch.error).toBe(rawError);
    expect(livePatch.errorType).toBe('RateLimitError');
    expect(livePatch.errorFrame).toEqual(frame);
    // Transcript notice message stays on existing string shape
    const noticeMsgs = livePatch.messages as Array<{ contentSegments?: Array<{ content?: string; detail?: string }> }>;
    expect(noticeMsgs[0]?.contentSegments?.[0]?.detail).toBe(rawError);

    const liveTelemetry = resolveSubagentTelemetry(
      {
        status: 'error',
        error: livePatch.error as string,
        errorType: livePatch.errorType as string,
        errorFrame: livePatch.errorFrame as Record<string, unknown>,
      },
      undefined,
    );

    // --- Entrance 2: history replay via foldTaskArtifact + projectSubagentHistory + taskRunFromWire ---
    const byTaskId = new Map<string, SubagentHistoryData>();
    const replayEvent: SSEEvent = {
      event: 'artifact',
      artifact_type: 'task',
      tool_call_id: 'call-1',
      payload: {
        task_id: 'k7Xm2p',
        task_run_id: 'run-1',
        action: 'init',
        status: 'error',
        description: 'Analyze quarterly filings',
        type: 'research',
        error: rawError,
        error_type: 'RateLimitError',
        error_frame: frame,
      },
    };
    foldTaskArtifact(byTaskId, replayEvent);
    const replayStore = createSubagentHistoryStore();
    projectSubagentHistory(
      {
        t: (k, o) => i18n.t(k, o),
        subagentHistory: replayStore,
        subagentStateRefsRef: { current: {} as Record<string, TaskRefs> },
      },
      byTaskId,
    );
    const replayEntry = replayStore.get().entries['task:k7Xm2p'];
    const replayRun: TaskRun = {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-1',
      ...taskRunFromWire(replayEvent.payload as Record<string, unknown>),
    };
    const replayTelemetry = resolveSubagentTelemetry(
      undefined,
      replayEntry,
      [replayRun],
      'call-1',
    );

    // --- Entrance 3: /status hydration via useSubagentTabs ---
    vi.spyOn(chatApi, 'getSubagentTaskStatus').mockResolvedValue({
      task_id: 'k7Xm2p',
      status: 'error',
      error: rawError,
      error_frame: frame,
      run_id: 'run-1',
    });

    const { result: tabsHook } = renderHook(
      () => {
        const cardState = useCardState({
          'subagent-task:k7Xm2p': {
            subagentData: {
              agentId: 'task:k7Xm2p',
              status: 'running',
              isActive: true,
              messages: [],
            },
          },
        });
        const tabs = useSubagentTabs({
          threadId: 'thread-1',
          workspaceId: 'ws-1',
          cards: cardState.cards,
          updateSubagentCard: cardState.updateSubagentCard,
          getSubagentHistory: () => null,
          resolveSubagentIdToAgentId: (id: string) => id,
          getTaskRuns: () => [],
          resolvedThreadIdRef: { current: 'thread-1' },
          activeAgentId: 'main',
          activeAgentIdRef: { current: 'main' },
          setActiveAgentId: () => {},
          saveScrollPosition: () => {},
          isLoadingHistory: false,
        } as unknown as Parameters<typeof useSubagentTabs>[0]);
        return { cards: cardState.cards, tabs };
      },
      { wrapper: ({ children }) => <Providers qc={qc}>{children}</Providers> },
    );

    await act(async () => {
      tabsHook.current.tabs.handleOpenSubagentTask({ subagentId: 'task:k7Xm2p' });
      await Promise.resolve();
      await Promise.resolve();
    });
    const hydratedCard = tabsHook.current.cards['subagent-task:k7Xm2p']?.subagentData;
    expect(hydratedCard?.errorFrame).toEqual(frame);
    const statusTelemetry = resolveSubagentTelemetry(hydratedCard, undefined);

    // Compare rendered SubagentRun detail text and SubagentStatusBar text across all 3 entrances
    const rowTexts: string[] = [];
    const barTexts: string[] = [];
    for (const [label, tel, errFrame] of [
      ['live', liveTelemetry, livePatch.errorFrame as Record<string, unknown>],
      ['replay', replayTelemetry, replayEntry.errorFrame],
      ['status', statusTelemetry, hydratedCard?.errorFrame],
    ] as const) {
      const r = renderSubagentRow(makeMember(`m-${label}`, 'error'), tel ?? {}, qc);
      rowTexts.push(screen.getByTestId('subagent-row-detail').textContent ?? '');
      r.unmount();

      const b = render(
        <Providers qc={qc}>
          <SubagentStatusBar
            agent={{ ...baseAgent, status: 'error', error: rawError, errorFrame: errFrame }}
          />
        </Providers>,
      );
      barTexts.push(b.container.textContent ?? '');
      b.unmount();
    }

    expect(rowTexts[0]).toContain('ChatGPT Plus');
    expect(rowTexts[0]).toBe(rowTexts[1]);
    expect(rowTexts[1]).toBe(rowTexts[2]);
    expect(barTexts[0]).toContain(i18n.t('chatView:chat.planLimitTitle', { plan: 'ChatGPT Plus' }));
    expect(barTexts[0]).toBe(barTexts[1]);
    expect(barTexts[1]).toBe(barTexts[2]);
  });
});

describe('subagentFailure — completed guard, non-model errors, and resume cleanup', () => {
  it('never renders errorFrame when card status is completed', () => {
    const qc = makeQueryClient();

    // Direct helper guard
    expect(
      renderSubagentErrorBanner(PLAN_LIMIT_WITH_UNTIL_FRAME, {
        status: 'completed',
        t: (k, o) => i18n.t(k, o),
        workspaceId: 'ws-1',
      }),
    ).toBeNull();

    // SubagentStatusBar with completed status + stale errorFrame
    render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'completed',
            error: 'stale error',
            errorFrame: PLAN_LIMIT_WITH_UNTIL_FRAME,
          }}
        />
      </Providers>,
    );
    expect(screen.queryByText(/ChatGPT Plus/)).toBeNull();
    expect(screen.queryByText('This agent stopped with an error')).toBeNull();

    // SubagentRun with completed status + errorFrame renders done state, not error copy
    renderSubagentRow(
      makeMember('m-done', 'completed'),
      {
        stopReason: 'stale error',
        errorFrame: PLAN_LIMIT_WITH_UNTIL_FRAME,
        lastText: 'Final report completed.',
      },
      qc,
    );
    expect(screen.getByTestId('subagent-row-detail').textContent).toBe('Final report completed.');
  });

  it('preserves non-model error fallback (transport_lost, workflow error, credit_stop)', () => {
    const qc = makeQueryClient();

    const barTransport = render(
      <Providers qc={qc}>
        <SubagentStatusBar
          agent={{
            ...baseAgent,
            status: 'error',
            error: 'transport_lost: quota exhausted 429',
          }}
        />
      </Providers>,
    );
    expect(screen.getByText('This agent stopped with an error')).toBeInTheDocument();
    expect(screen.getByText('transport_lost: quota exhausted 429')).toBeInTheDocument();
    barTransport.unmount();

    // Credit stop keeps inline row blank
    const rowCredit = renderSubagentRow(
      makeMember('m-credit', 'cancelled'),
      {
        stopReason: 'Monthly credit limit reached.',
        stopReasonType: CREDIT_STOP_ERROR_TYPE,
      },
      qc,
    );
    expect(screen.queryByTestId('subagent-row-detail')).toBeNull();
    rowCredit.unmount();
  });

  it('clears errorFrame on resume event and on replay folding a completed successor run', () => {
    // 1. Live resume event clears errorFrame on both history store and card
    const subagentHistory = createSubagentHistoryStore();
    subagentHistory.putEntries({
      'task:k7Xm2p': {
        taskId: 'task:k7Xm2p',
        description: 'Analyze filings',
        prompt: 'Analyze filings',
        type: 'research',
        messages: [],
        status: 'error',
        error: 'rate limit',
        errorType: 'RateLimitError',
        errorFrame: RATE_LIMIT_OWN_KEY_FRAME,
        toolCalls: 0,
        tokenUsage: ZERO,
        currentTool: '',
      },
    });
    const cardUpdates: Array<{ id: string; patch: Record<string, unknown> }> = [];
    const processEvent = makeStreamProcessor(subagentHistory, cardUpdates);

    processEvent({
      event: 'artifact',
      artifact_type: 'task',
      payload: {
        task_id: 'k7Xm2p',
        action: 'resume',
        type: 'research',
        prompt: 'Continue',
      },
    } as SSEEvent);

    expect(subagentHistory.get().entries['task:k7Xm2p'].errorFrame).toBeUndefined();
    const resumePatch = cardUpdates.find((u) => u.patch.status === 'active')?.patch;
    expect(resumePatch).toBeDefined();
    expect('errorFrame' in (resumePatch ?? {})).toBe(true);
    expect(resumePatch?.errorFrame).toBeUndefined();

    // 2. Replay folding: round 1 failed with frame, round 2 succeeded -> history clears errorFrame
    //    while round 1's own TaskRun still keeps round 1's errorFrame for round 1's inline row.
    const byTaskId = new Map<string, SubagentHistoryData>();
    const r1: SSEEvent = {
      event: 'artifact',
      artifact_type: 'task',
      tool_call_id: 'call-1',
      payload: {
        task_id: 'k7Xm2p',
        task_run_id: 'run-1',
        action: 'init',
        status: 'error',
        started_ms: 1000,
        finished_ms: 2000,
        error: 'rate limited',
        error_type: 'RateLimitError',
        error_frame: RATE_LIMIT_OWN_KEY_FRAME,
      },
    };
    const r2: SSEEvent = {
      event: 'artifact',
      artifact_type: 'task',
      tool_call_id: 'call-2',
      payload: {
        task_id: 'k7Xm2p',
        task_run_id: 'run-2',
        action: 'resume',
        status: 'completed',
        started_ms: 3000,
        finished_ms: 4000,
      },
    };
    foldTaskArtifact(byTaskId, r1);
    foldTaskArtifact(byTaskId, r2);
    expect(byTaskId.get('task:k7Xm2p')?.status).toBe('completed');
    expect(byTaskId.get('task:k7Xm2p')?.errorFrame).toBeUndefined();

    const runs: TaskRun[] = [
      { taskId: 'task:k7Xm2p', launchToolCallId: 'call-1', ...taskRunFromWire(r1.payload as Record<string, unknown>) },
      { taskId: 'task:k7Xm2p', launchToolCallId: 'call-2', ...taskRunFromWire(r2.payload as Record<string, unknown>) },
    ];
    const r1Tel = resolveSubagentTelemetry(undefined, byTaskId.get('task:k7Xm2p'), runs, 'call-1');
    const r2Tel = resolveSubagentTelemetry(undefined, byTaskId.get('task:k7Xm2p'), runs, 'call-2');
    expect(r1Tel?.errorFrame).toEqual(RATE_LIMIT_OWN_KEY_FRAME);
    expect(r2Tel?.errorFrame).toBeUndefined();
  });

  it('ignores error_frame from a late /status response belonging to an earlier run while still handling status', async () => {
    const qc = makeQueryClient();
    let resolveLateStatus!: (val: Awaited<ReturnType<typeof chatApi.getSubagentTaskStatus>>) => void;
    const statusSpy = vi.spyOn(chatApi, 'getSubagentTaskStatus').mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveLateStatus = resolve;
        }),
    );

    const { result } = renderHook(
      () => {
        const cardState = useCardState({
          'subagent-task:k7Xm2p': {
            subagentData: {
              agentId: 'task:k7Xm2p',
              status: 'running',
              isActive: true,
              messages: [],
            },
          },
        });
        const [runs, setRuns] = React.useState<TaskRunIndex>(() =>
          putTaskRun(new Map(), 'run-1', { taskId: 'task:k7Xm2p', startedAtMs: 1_000 }),
        );
        const getTaskRuns = React.useCallback((id: string) => runsOfTask(runs, id), [runs]);
        const putRun = React.useCallback(
          (runId: string, patch: TaskRun) => setRuns((prev) => putTaskRun(prev, runId, patch)),
          [],
        );
        const tabs = useSubagentTabs({
          threadId: 'thread-1',
          workspaceId: 'ws-1',
          cards: cardState.cards,
          updateSubagentCard: cardState.updateSubagentCard,
          getSubagentHistory: () => null,
          resolveSubagentIdToAgentId: (id: string) => id,
          getTaskRuns,
          putTaskRun: putRun,
          resolvedThreadIdRef: { current: 'thread-1' },
          activeAgentId: 'main',
          activeAgentIdRef: { current: 'main' },
          setActiveAgentId: () => {},
          saveScrollPosition: () => {},
          isLoadingHistory: false,
        } as unknown as Parameters<typeof useSubagentTabs>[0]);
        return { cards: cardState.cards, tabs, putRun };
      },
      { wrapper: ({ children }) => <Providers qc={qc}>{children}</Providers> },
    );

    // Trigger /status fetch while task is on run-1
    act(() => {
      result.current.tabs.handleOpenSubagentTask({ subagentId: 'task:k7Xm2p' });
    });
    expect(statusSpy).toHaveBeenCalledTimes(1);

    // Before /status resolves, the task advances to run-2
    act(() => {
      result.current.putRun('run-2', { taskId: 'task:k7Xm2p', startedAtMs: 2_000 });
    });

    // Late /status response for run-1 finally lands
    await act(async () => {
      resolveLateStatus({
        task_id: 'k7Xm2p',
        status: 'error',
        error: 'stale run-1 error',
        error_frame: RATE_LIMIT_OWN_KEY_FRAME,
        run_id: 'run-1',
        started_ms: 1_000,
        finished_ms: 1_500,
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    const card = result.current.cards['subagent-task:k7Xm2p']?.subagentData;
    // 这是沿用上游的现有行为（迟到的 /status 写状态），不是期望行为；只验证陈旧 run-1 的 errorFrame 不会被写入
    expect(card?.status).toBe('error');
    expect(card?.errorFrame).toBeUndefined();
  });

  it('keeps a manually collapsed subagent group collapsed when a member receives an errorFrame', () => {
    const qc = makeQueryClient();
    const membersLive = [makeMember('g-1', 'running'), makeMember('g-2', 'running')];
    const membersAfterFail = [makeMember('g-1', 'error'), makeMember('g-2', 'running')];
    const telLive: Record<string, SubagentTelemetry> = {
      'g-1': { toolCalls: 0, tokenUsage: ZERO, startedAtMs: NOW - 5_000 },
      'g-2': { toolCalls: 0, tokenUsage: ZERO, startedAtMs: NOW - 5_000 },
    };
    const telAfterFail: Record<string, SubagentTelemetry> = {
      'g-1': {
        toolCalls: 0,
        tokenUsage: ZERO,
        startedAtMs: NOW - 5_000,
        finishedAtMs: NOW,
        stopReason: String(RATE_LIMIT_OWN_KEY_FRAME.error),
        errorFrame: RATE_LIMIT_OWN_KEY_FRAME,
      },
      'g-2': { toolCalls: 0, tokenUsage: ZERO, startedAtMs: NOW - 5_000 },
    };

    const view = render(
      <Providers qc={qc}>
        <SubagentTelemetryContext.Provider value={{ resolve: (id) => telLive[id], followsRuns: true }}>
          <SubagentRun members={membersLive} />
        </SubagentTelemetryContext.Provider>
      </Providers>,
    );

    const toggle = screen.getByRole('button', { expanded: true });
    expect(screen.getAllByTestId('subagent-row')).toHaveLength(2);

    // User manually collapses the live group
    fireEvent.click(toggle);
    expect(screen.getByRole('button', { expanded: false })).toBeInTheDocument();

    // Member 1 fails and receives a structured errorFrame; group must stay collapsed
    view.rerender(
      <Providers qc={qc}>
        <SubagentTelemetryContext.Provider value={{ resolve: (id) => telAfterFail[id], followsRuns: true }}>
          <SubagentRun members={membersAfterFail} />
        </SubagentTelemetryContext.Provider>
      </Providers>,
    );
    expect(screen.getByRole('button', { expanded: false })).toBeInTheDocument();
  });

  it('picks card as the single failure source when card has only errorFrame and history has credit_stop', () => {
    const qc = makeQueryClient();
    const telemetry = resolveSubagentTelemetry(
      {
        status: 'error',
        errorFrame: RATE_LIMIT_OWN_KEY_FRAME,
      },
      {
        status: 'cancelled',
        error: 'Monthly credit limit reached (50/50 credits)',
        errorType: CREDIT_STOP_ERROR_TYPE,
      },
    );
    expect(telemetry?.errorFrame).toEqual(RATE_LIMIT_OWN_KEY_FRAME);
    expect(telemetry?.stopReason).toBeUndefined();
    expect(telemetry?.stopReasonType).toBeUndefined();

    renderSubagentRow(makeMember('m-single-src', 'error'), telemetry ?? {}, qc);
    const detail = screen.getByTestId('subagent-row-detail').textContent ?? '';
    expect(detail).toContain('Test Model');
    expect(detail).toContain('429');
  });

  it('an earlier run with its own ledger frame does not take the latest run\'s credit_stop reason', () => {
    const history = {
      error: 'Monthly credit limit reached (50/50 credits)',
      errorType: CREDIT_STOP_ERROR_TYPE,
    };
    const earlier = resolveSubagentFailureReason(
      undefined,
      history,
      { errorFrame: RATE_LIMIT_OWN_KEY_FRAME },
      { to: 2000 },
    );
    expect(earlier).toEqual({ errorFrame: RATE_LIMIT_OWN_KEY_FRAME });

    const latest = resolveSubagentFailureReason(undefined, history, {}, { to: Infinity });
    expect(latest).toEqual({ stopReason: history.error, stopReasonType: CREDIT_STOP_ERROR_TYPE });
  });

  it('formats inline row text using the explicit clock and modelName context', () => {
    const text = subagentRowFailureText(PLAN_LIMIT_WITH_UNTIL_FRAME, {
      t: (k, o) => i18n.t(k, o),
      clock: { locale: 'en-US', zone: 'Asia/Shanghai', now: NOW },
      modelName: (id) => `Display:${id}`,
      workspaceId: 'ws-1',
    });
    expect(text).toContain('ChatGPT Plus');
    // 12:30 UTC == 20:30 (8:30 PM) in Asia/Shanghai
    expect(text).toMatch(/8:30|20:30/);
  });

  it('attributes a late live SSE error frame to its own earlier run instead of overwriting the newer run card', () => {
    const subagentHistory = createSubagentHistoryStore();
    const cardUpdates: Array<{ id: string; patch: Record<string, unknown> }> = [];
    const processEvent = makeStreamProcessor(subagentHistory, cardUpdates);

    // Two sequential runs on the same task: run-1 then run-2.
    subagentHistory.runs.put('run-1', {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-1',
      startedAtMs: 1_000,
    });
    subagentHistory.runs.put('run-2', {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-2',
      startedAtMs: 2_000,
    });

    // runId is stored directly on the TaskRun record.
    expect(subagentHistory.get().runs.get('run-1')?.runId).toBe('run-1');
    expect(subagentHistory.get().runs.get('run-2')?.runId).toBe('run-2');

    // Late SSE error frame from run-1 arrives while run-2 is the latest run.
    processEvent({
      event: 'error',
      agent: 'task:k7Xm2p',
      _runId: 'run-1',
      error: 'Error code: 429 - rate_limit_error: Too many requests',
      error_frame: RATE_LIMIT_OWN_KEY_FRAME,
    } as SSEEvent);

    // Shared task card must NOT receive run-1's error / errorFrame.
    const latestCardPatch = cardUpdates[cardUpdates.length - 1]?.patch ?? {};
    expect(latestCardPatch.error).toBeUndefined();
    expect(latestCardPatch.errorFrame).toBeUndefined();

    // Round 1 shows the failure card; round 2 shows none.
    const runs = runsOfTask(subagentHistory.get().runs, 'task:k7Xm2p');
    const r1Tel = resolveSubagentTelemetry(latestCardPatch, undefined, runs, 'call-1');
    const r2Tel = resolveSubagentTelemetry(latestCardPatch, undefined, runs, 'call-2');
    expect(r1Tel?.errorFrame).toEqual(RATE_LIMIT_OWN_KEY_FRAME);
    expect(r2Tel?.errorFrame).toBeUndefined();
  });

  it('still stamps the task card when a live SSE error frame belongs to the current latest run', () => {
    const subagentHistory = createSubagentHistoryStore();
    const cardUpdates: Array<{ id: string; patch: Record<string, unknown> }> = [];
    const processEvent = makeStreamProcessor(subagentHistory, cardUpdates);

    subagentHistory.runs.put('run-1', {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-1',
      startedAtMs: 1_000,
    });
    subagentHistory.runs.put('run-2', {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-2',
      startedAtMs: 2_000,
    });

    processEvent({
      event: 'error',
      agent: 'task:k7Xm2p',
      _runId: 'run-2',
      error: 'Error code: 429 - rate_limit_error: Too many requests',
      error_frame: RATE_LIMIT_OWN_KEY_FRAME,
    } as SSEEvent);

    const latestCardPatch = cardUpdates[cardUpdates.length - 1]?.patch ?? {};
    expect(latestCardPatch.errorFrame).toEqual(RATE_LIMIT_OWN_KEY_FRAME);
    expect(subagentHistory.get().runs.get('run-2')?.errorFrame).toEqual(RATE_LIMIT_OWN_KEY_FRAME);
    expect(subagentHistory.get().runs.get('run-1')?.errorFrame).toBeUndefined();
  });

  it('drops round-1 late 429 from the shared task card once round-2 chan_open arrives after resume', () => {
    const subagentHistory = createSubagentHistoryStore();
    const cardUpdates: Array<{ id: string; patch: Record<string, unknown> }> = [];
    const processEvent = makeStreamProcessor(subagentHistory, cardUpdates);

    // Round 1 is registered.
    subagentHistory.runs.put('run-1', {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-1',
      startedAtMs: 1_000,
    });

    // 1. Round 2 resume arrives first (clears prior error/errorFrame/errorRunId on card & history).
    processEvent({
      event: 'artifact',
      artifact_type: 'task',
      payload: {
        task_id: 'k7Xm2p',
        action: 'resume',
        type: 'research',
        prompt: 'Continue',
      },
    } as SSEEvent);

    // 2. Round 1 429 arrives late while run-2 chan_open has not arrived yet.
    processEvent({
      event: 'error',
      agent: 'task:k7Xm2p',
      _runId: 'run-1',
      error: 'Error code: 429 - rate_limit_error: Too many requests',
      error_frame: RATE_LIMIT_OWN_KEY_FRAME,
    } as SSEEvent);

    // Merge card patches as useCardState does.
    const card = cardUpdates.reduce<Record<string, unknown>>(
      (acc, u) => ({ ...acc, ...u.patch }),
      {},
    );
    expect(card.errorRunId).toBe('run-1');

    // 3. Round 2 chan_open arrives last.
    subagentHistory.runs.put('run-2', {
      taskId: 'task:k7Xm2p',
      launchToolCallId: 'call-2',
      startedAtMs: 2_000,
    });

    const runs = runsOfTask(subagentHistory.get().runs, 'task:k7Xm2p');
    const r1Tel = resolveSubagentTelemetry(card, undefined, runs, 'call-1');
    const r2Tel = resolveSubagentTelemetry(card, undefined, runs, 'call-2');

    // Round 1 keeps its own 429 frame; round 2 shows no failure reason at all.
    expect(r1Tel?.errorFrame).toEqual(RATE_LIMIT_OWN_KEY_FRAME);
    expect(r2Tel?.errorFrame).toBeUndefined();
    expect(r2Tel?.stopReason).toBeUndefined();

    // When round 2 later emits its own error, round 2 shows round 2's reason.
    processEvent({
      event: 'error',
      agent: 'task:k7Xm2p',
      _runId: 'run-2',
      error: 'plan limit reached',
      error_frame: PLAN_LIMIT_WITH_UNTIL_FRAME,
    } as SSEEvent);
    const cardAfterR2Error = cardUpdates.reduce<Record<string, unknown>>(
      (acc, u) => ({ ...acc, ...u.patch }),
      {},
    );
    expect(cardAfterR2Error.errorRunId).toBe('run-2');
    const r2FailedTel = resolveSubagentTelemetry(cardAfterR2Error, undefined, runsOfTask(subagentHistory.get().runs, 'task:k7Xm2p'), 'call-2');
    expect(r2FailedTel?.errorFrame).toEqual(PLAN_LIMIT_WITH_UNTIL_FRAME);
    expect(r2FailedTel?.stopReason).toBe('plan limit reached');
  });

  it('withCurrentRunError returns the same object for the same card and runId and strips stale failure fields', () => {
    expect(withCurrentRunError(undefined, 'run-2')).toBeUndefined();

    const card = {
      agentId: 'task:k7Xm2p',
      status: 'running',
      error: 'Error code: 429',
      errorType: 'RateLimitError',
      errorFrame: RATE_LIMIT_OWN_KEY_FRAME,
      errorRunId: 'run-1',
    };

    // Matching runId or absent runId returns the exact same card reference.
    expect(withCurrentRunError(card, 'run-1')).toBe(card);
    expect(withCurrentRunError(card, undefined)).toBe(card);

    // Different runId strips the 4 failure fields and caches the copy per (card, runId).
    const strippedA = withCurrentRunError(card, 'run-2');
    const strippedB = withCurrentRunError(card, 'run-2');
    expect(strippedA).toBe(strippedB);
    expect(strippedA).not.toBe(card);
    expect(strippedA).toEqual({ agentId: 'task:k7Xm2p', status: 'running' });
    expect('error' in (strippedA ?? {})).toBe(false);
    expect('errorType' in (strippedA ?? {})).toBe(false);
    expect('errorFrame' in (strippedA ?? {})).toBe(false);
    expect('errorRunId' in (strippedA ?? {})).toBe(false);
  });
});

describe('failure fields replace as one group', () => {
  it('a later failure without a frame clears the earlier frame', () => {
    const putRun = vi.fn();
    const first = recordSubagentErrorEvent(
      { _runId: 'r1', error_type: 'rate_limit', error_frame: { status: 429 } }, 't1', '限流', 'r1', putRun,
    );
    const second = recordSubagentErrorEvent({ _runId: 'r2' }, 't1', '普通失败', 'r2', putRun);
    const card = { ...first, ...second };
    expect(card).toMatchObject({ error: '普通失败', errorRunId: 'r2' });
    expect(card.errorFrame).toBeUndefined();
    expect(card.errorType).toBeUndefined();
  });

  it('a failure without a run id clears the earlier run stamp', () => {
    const patch = recordSubagentErrorEvent({}, 't1', '失败', 'r2', vi.fn());
    expect(patch).toHaveProperty('errorRunId', undefined);
  });
});
