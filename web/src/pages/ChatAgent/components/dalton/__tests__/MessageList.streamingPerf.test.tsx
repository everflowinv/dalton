// DALTON-HOOK(perf-streaming): unit tests for append-only chunked MessageList streaming cache
import { describe, it, expect, vi, afterEach } from 'vitest';
import { act, fireEvent, render, renderHook } from '@testing-library/react';
import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { findSettledPrefixEnd, useMessageListChunks } from '@/lib/dalton/streamingListCache';
import * as turnProjection from '../../messageList/turnProjection';
import * as turnFiles from '../../../utils/turnFiles';
import * as contentProjection from '../../messageList/contentProjection';
import { MessageActionsProvider } from '../../messageList/MessageActionsContext';
import { ProseTyping } from '../../messageList/proseTyping';
import type { ShownPlan } from '../../messageList/requestPlans';
import type { MessageRecord } from '../../messageList/types';

vi.mock('@/lib/framer', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/framer')>();
  const ReactMod = await import('react');
  const cache = new Map<string, React.ComponentType<Record<string, unknown>>>();
  const motion = new Proxy(
    {},
    {
      get: (_t, tag: string) => {
        let Comp = cache.get(tag);
        if (!Comp) {
          Comp = ReactMod.forwardRef(({ children, ...rest }: Record<string, unknown>, ref) =>
            ReactMod.createElement(tag, { ref, ...rest }, children as React.ReactNode)) as React.ComponentType<Record<string, unknown>>;
          cache.set(tag, Comp);
        }
        return Comp;
      },
    },
  );
  return {
    ...actual,
    motion,
    AnimatePresence: ({ children }: { children?: React.ReactNode }) => children ?? null,
    animate: (_from: number, to: number, opts?: { onUpdate?: (v: number) => void; onComplete?: () => void }) => {
      opts?.onUpdate?.(to);
      opts?.onComplete?.();
      return { stop: () => {} };
    },
  };
});
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (k: string) => k }),
}));
vi.mock('../../Markdown', () => ({
  default: ({ content }: { content: string }) => <div data-testid="md">{content}</div>,
}));
vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: null }) }));
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'dark', setTheme: () => {} }),
}));

import MessageList from '../../MessageList';

const T0 = Date.UTC(2026, 10, 1, 9, 0, 0);

function makeHistory(turns: number): MessageRecord[] {
  const out: MessageRecord[] = [];
  for (let t = 0; t < turns; t++) {
    out.push(
      {
        id: `u-${t}`,
        role: 'user',
        content: `Prompt ${t}`,
        turnIndex: t,
        timestamp: T0 + t * 60_000,
      },
      {
        id: `a-${t}`,
        role: 'assistant',
        content: `Answer ${t}`,
        contentSegments: [{ type: 'text', content: `Answer ${t}`, order: 0 }],
        turnIndex: t,
        timestamp: T0 + t * 60_000 + 1_000,
        completedAt: T0 + t * 60_000 + 5_000,
        isStreaming: false,
      },
    );
  }
  return out;
}

describe('streamingListCache prefix split helpers', () => {
  it('produces identical projections to full projectTurns across stamped, unstamped, steering, and notification histories', () => {
    const cases: MessageRecord[][] = [
      [...makeHistory(10), { id: 'u-10', role: 'user', content: 'Q', turnIndex: 10 }, { id: 'a-10', role: 'assistant', content: 'A', turnIndex: 10, isStreaming: true }],
      // Unstamped transcript
      [
        { id: 'u0', role: 'user', content: 'Q0' },
        { id: 'a0', role: 'assistant', content: 'A0' },
        { id: 'u1', role: 'user', content: 'Q1' },
        { id: 'a1', role: 'assistant', content: 'A1', isStreaming: true },
      ],
      // Steering continuation in the active turn
      [
        ...makeHistory(5),
        { id: 'u-5', role: 'user', content: 'Q5', turnIndex: 5 },
        { id: 'a-5', role: 'assistant', content: 'A5', turnIndex: 5 },
        { id: 's-5', role: 'user', content: 'steer', turnIndex: 5, steering: true },
        { id: 'a-5b', role: 'assistant', content: 'A5b', turnIndex: 5, steeringContinuation: true, isStreaming: true },
      ],
      // Notification immediately preceding the active turn
      [
        ...makeHistory(4),
        { id: 'n-comp', role: 'notification', content: 'Compacted' },
        { id: 'u-4', role: 'user', content: 'Q4', turnIndex: 4 },
        { id: 'a-4', role: 'assistant', content: 'A4', turnIndex: 4, isStreaming: true },
      ],
    ];

    for (const messages of cases) {
      const splitAt = findSettledPrefixEnd(messages);
      expect(splitAt).toBeGreaterThan(0);
      const counterOut = { next: 0 };
      const prefixProjected = turnProjection.projectTurns(messages.slice(0, splitAt), 0, 0, counterOut);
      const tailProjected = turnProjection.projectTurns(
        messages.slice(splitAt),
        splitAt,
        counterOut.next,
      );
      expect([...prefixProjected, ...tailProjected]).toEqual(turnProjection.projectTurns(messages));
    }
  });
});

describe('MessageList long-history streaming cache', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('reuses settled history derivations and DOM nodes across streamed frames so per-frame work stays O(1) in history size', () => {
    const projectTurnsSpy = vi.spyOn(turnProjection, 'projectTurns');
    const turnFilesSpy = vi.spyOn(turnFiles, 'turnFilesByTurn');

    const historyTurns = 40;
    const history = makeHistory(historyTurns);
    const activeUser: MessageRecord = {
      id: `u-${historyTurns}`,
      role: 'user',
      content: 'Stream this turn',
      turnIndex: historyTurns,
      timestamp: T0 + historyTurns * 60_000,
    };
    const makeActiveAssistant = (text: string, isStreaming: boolean): MessageRecord => ({
      id: `a-${historyTurns}`,
      role: 'assistant',
      content: text,
      contentSegments: [{ type: 'text', content: text, order: 0 }],
      turnIndex: historyTurns,
      timestamp: T0 + historyTurns * 60_000 + 1_000,
      isStreaming,
      ...(isStreaming ? {} : { completedAt: T0 + historyTurns * 60_000 + 8_000 }),
    });

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrap = (messages: MessageRecord[], isLoading: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MessageList messages={messages} isLoading={isLoading} />
      </QueryClientProvider>
    );

    // Initial render of turn 40 streaming over 40 settled turns (80 history messages).
    const view = render(wrap([...history, activeUser, makeActiveAssistant('Start', true)], true));
    const settledNodeBefore = view.container.querySelector('[data-message-id="a-0"]');
    const activeNodeBefore = view.container.querySelector(`[data-message-id="a-${historyTurns}"]`);
    expect(settledNodeBefore).not.toBeNull();
    expect(activeNodeBefore).not.toBeNull();

    projectTurnsSpy.mockClear();
    turnFilesSpy.mockClear();

    // Stream 20 chunks into the active assistant bubble (trailing space completes word boundary for useAnimatedText).
    for (let c = 1; c <= 20; c++) {
      act(() => {
        view.rerender(wrap([...history, activeUser, makeActiveAssistant(`Start chunk ${c} `, true)], true));
      });
    }

    // Settled prefix never re-ran `projectTurns` across all 20 streamed frames (only the 2-message active tail did).
    for (const [slice] of projectTurnsSpy.mock.calls) {
      expect(slice).toHaveLength(2);
    }
    // `turnFilesByTurn` was called ONLY with the 2-message active tail, never the 80-message history.
    expect(turnFilesSpy).toHaveBeenCalledTimes(20);
    for (const call of turnFilesSpy.mock.calls) {
      expect(call[0]).toHaveLength(2);
    }

    // Both settled and active DOM nodes stayed mounted in place.
    expect(view.container.querySelector('[data-message-id="a-0"]')).toBe(settledNodeBefore);
    expect(view.container.querySelector(`[data-message-id="a-${historyTurns}"]`)).toBe(activeNodeBefore);
    expect(activeNodeBefore?.textContent).toContain('Start chunk 20');

    // Settle the turn: active bubble must stay mounted (no remount when moving to settled) and show final text.
    act(() => {
      view.rerender(wrap([...history, activeUser, makeActiveAssistant('Start chunk 20 done', false)], false));
    });
    expect(view.container.querySelector(`[data-message-id="a-${historyTurns}"]`)).toBe(activeNodeBefore);
    expect(activeNodeBefore?.textContent).toContain('Start chunk 20 done');

    view.unmount();
  });

  it('places fork dividers accurately whether they land in the settled prefix or active tail', () => {
    const history = makeHistory(4);
    const activeUser: MessageRecord = { id: 'u-4', role: 'user', content: 'Own turn', turnIndex: 4, timestamp: T0 + 240_000 };
    const activeAssistant: MessageRecord = {
      id: 'a-4',
      role: 'assistant',
      content: 'Streaming',
      contentSegments: [{ type: 'text', content: 'Streaming', order: 0 }],
      turnIndex: 4,
      timestamp: T0 + 241_000,
      isStreaming: true,
    };
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const renderWithDivider = (turnBase: number) => render(
      <QueryClientProvider client={queryClient}>
        <MessageList
          messages={[...history, activeUser, activeAssistant]}
          isLoading
          forkDivider={{
            event: 'fork_divider',
            turn_base: turnBase,
            source_thread_id: 'src-1',
            state: 'shown',
            shown_through: turnBase > 0 ? turnBase - 1 : null,
            segments: [],
          }}
        />
      </QueryClientProvider>,
    );

    const rowOrder = (container: HTMLElement): string[] => {
      const divider = container.querySelector('[data-testid="fork-divider"]');
      const parent = divider?.parentElement;
      if (!parent) return [];
      return [...parent.children].map((el) => {
        if (el.getAttribute('data-testid') === 'fork-divider') return 'FORK_DIVIDER';
        return el.querySelector('[data-message-id]')?.getAttribute('data-message-id') ?? 'OTHER';
      });
    };

    // Divider inside settled prefix (before turn 2)
    const inPrefix = renderWithDivider(2);
    expect(inPrefix.container.querySelectorAll('[data-testid="fork-divider"]')).toHaveLength(1);
    expect(rowOrder(inPrefix.container)).toEqual([
      'u-0', 'a-0', 'u-1', 'a-1', 'FORK_DIVIDER', 'u-2', 'a-2', 'u-3', 'a-3', 'u-4', 'a-4',
    ]);
    inPrefix.unmount();

    // Divider at tail boundary (before turn 4)
    const inTail = renderWithDivider(4);
    expect(inTail.container.querySelectorAll('[data-testid="fork-divider"]')).toHaveLength(1);
    expect(rowOrder(inTail.container)).toEqual([
      'u-0', 'a-0', 'u-1', 'a-1', 'u-2', 'a-2', 'u-3', 'a-3', 'FORK_DIVIDER', 'u-4', 'a-4',
    ]);
    inTail.unmount();

    // Divider past all turns (no own turns yet)
    const atEnd = renderWithDivider(99);
    expect(atEnd.container.querySelectorAll('[data-testid="fork-divider"]')).toHaveLength(1);
    expect(rowOrder(atEnd.container)).toEqual([
      'u-0', 'a-0', 'u-1', 'a-1', 'u-2', 'a-2', 'u-3', 'a-3', 'u-4', 'a-4', 'FORK_DIVIDER',
    ]);
    atEnd.unmount();
  });

  it('anchors settled history as prefix so Send appends into tail without re-projecting history', () => {
    const projectTurnsSpy = vi.spyOn(turnProjection, 'projectTurns');
    const history = makeHistory(40);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrap = (messages: MessageRecord[], isLoading: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MessageList messages={messages} isLoading={isLoading} />
      </QueryClientProvider>
    );

    const view = render(wrap(history, false));
    const lastSettledBefore = view.container.querySelector('[data-message-id="a-39"]');
    expect(lastSettledBefore).not.toBeNull();

    projectTurnsSpy.mockClear();

    // Send appends a new user message and flips isLoading -> true: prefix stays anchored (`projectTurns` only touches the 1-message new tail).
    const u40: MessageRecord = { id: 'u-40', role: 'user', content: 'New send', turnIndex: 40, timestamp: T0 + 40 * 60_000 };
    act(() => {
      view.rerender(wrap([...history, u40], true));
    });
    for (const [slice] of projectTurnsSpy.mock.calls) {
      expect(slice).toHaveLength(1);
      expect(slice[0].id).toBe('u-40');
    }
    expect(view.container.querySelector('[data-message-id="a-39"]')).toBe(lastSettledBefore);
    expect(view.container.querySelector('[data-message-id="u-40"]')).not.toBeNull();

    view.unmount();
  });

  it('decouples isLoading and fresh empty plans Maps from settled prefix bubbles while preserving action bar visibility', () => {
    const projectTurnsSpy = vi.spyOn(turnProjection, 'projectTurns');
    const projectContentSpy = vi.spyOn(contentProjection, 'projectMessageContent');
    const onEditMessage = vi.fn<(id: string, content: string) => void>();
    const onRegenerate = vi.fn<(id: string) => void>();
    const onForkFromTurn = vi.fn<(turnIndex: number) => Promise<void>>().mockResolvedValue(undefined);
    const actions = { onEditMessage, onRegenerate, onForkFromTurn };
    const history = makeHistory(20);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    const wrap = (messages: MessageRecord[], isLoading: boolean, plans: ReadonlyMap<string, ShownPlan>) => (
      <QueryClientProvider client={queryClient}>
        <MessageActionsProvider actions={actions}>
          <MessageList messages={messages} isLoading={isLoading} plans={plans} />
        </MessageActionsProvider>
      </QueryClientProvider>
    );

    const view = render(wrap(history, false, new Map()));
    const bubbleOf = (id: string) => view.container.querySelector(`[data-message-id="${id}"]`);
    expect(bubbleOf('u-0')?.querySelector('button[title="chatView:chat.actions.editMessage"]')).not.toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.regenerate"]')).not.toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.forkFromHere"]')).not.toBeNull();

    projectTurnsSpy.mockClear();
    projectContentSpy.mockClear();

    // Idle host re-renders (e.g. during scroll) with unchanged settled history and isLoading=false
    // must not re-project or re-render settled prefix bubbles.
    for (let i = 0; i < 3; i++) {
      act(() => {
        view.rerender(wrap(history, false, new Map()));
      });
    }
    expect(projectTurnsSpy).not.toHaveBeenCalled();
    expect(projectContentSpy).not.toHaveBeenCalled();

    // Send click: appends u-20, flips isLoading -> true, passes a fresh empty plans Map.
    const u20: MessageRecord = { id: 'u-20', role: 'user', content: 'Next question', turnIndex: 20, timestamp: T0 + 20 * 60_000 };
    act(() => {
      view.rerender(wrap([...history, u20], true, new Map()));
    });

    // Neither projectTurns nor projectMessageContent runs on any settled prefix message.
    for (const [slice] of projectTurnsSpy.mock.calls) {
      expect(slice.length).toBeLessThanOrEqual(2);
      expect(slice.some((m) => m.id === 'u-0' || m.id === 'a-0' || m.id === 'a-19')).toBe(false);
    }
    const touchedIdsOnSend = projectContentSpy.mock.calls.map(([msg]) => msg.id);
    expect(touchedIdsOnSend).not.toContain('u-0');
    expect(touchedIdsOnSend).not.toContain('a-0');
    expect(touchedIdsOnSend).not.toContain('a-19');

    // Action bar visibility matches upstream: edit/copy/regenerate hidden during loading, fork stays visible.
    expect(bubbleOf('u-0')?.querySelector('button[title="chatView:chat.actions.editMessage"]')).toBeNull();
    expect(bubbleOf('u-0')?.querySelector('button[title="chatView:chat.actions.copyMessage"]')).toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.regenerate"]')).toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.copyMessage"]')).toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.forkFromHere"]')).not.toBeNull();

    // Streaming chunks + fresh empty plans Maps never re-render the settled prefix.
    projectContentSpy.mockClear();
    for (let i = 1; i <= 5; i++) {
      const a20: MessageRecord = {
        id: 'a-20',
        role: 'assistant',
        content: `Chunk ${i}`,
        contentSegments: [{ type: 'text', content: `Chunk ${i}`, order: 0 }],
        isStreaming: true,
        turnIndex: 20,
        timestamp: T0 + 20 * 60_000 + 1000,
      };
      act(() => {
        view.rerender(wrap([...history, u20, a20], true, new Map()));
      });
    }
    const touchedIdsOnStream = projectContentSpy.mock.calls.map(([msg]) => msg.id);
    expect(touchedIdsOnStream).not.toContain('a-0');
    expect(touchedIdsOnStream).not.toContain('a-19');

    // Turn End: flips isLoading -> false, fresh empty plans Map.
    projectContentSpy.mockClear();
    const a20Final: MessageRecord = {
      id: 'a-20',
      role: 'assistant',
      content: 'Chunk 5 final',
      contentSegments: [{ type: 'text', content: 'Chunk 5 final', order: 0 }],
      isStreaming: false,
      turnIndex: 20,
      timestamp: T0 + 20 * 60_000 + 1000,
    };
    act(() => {
      view.rerender(wrap([...history, u20, a20Final], false, new Map()));
    });
    for (const [slice] of projectTurnsSpy.mock.calls) {
      expect(slice.length).toBeLessThanOrEqual(2);
      expect(slice.some((m) => m.id === 'u-0' || m.id === 'a-0' || m.id === 'a-19')).toBe(false);
    }
    const touchedIdsOnEnd = projectContentSpy.mock.calls.map(([msg]) => msg.id);
    expect(touchedIdsOnEnd).not.toContain('a-0');
    expect(touchedIdsOnEnd).not.toContain('a-19');

    // History action buttons reappear once loading ends.
    expect(bubbleOf('u-0')?.querySelector('button[title="chatView:chat.actions.editMessage"]')).not.toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.regenerate"]')).not.toBeNull();
    expect(bubbleOf('a-0')?.querySelector('button[title="chatView:chat.actions.copyMessage"]')).not.toBeNull();

    view.unmount();
  });

  it('preserves manual TurnFold expansion when sending a 2nd turn after a single settled turn', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrap = (messages: MessageRecord[], isLoading: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MessageList messages={messages} isLoading={isLoading} />
      </QueryClientProvider>
    );

    const turn0: MessageRecord[] = [
      { id: 'u-0', role: 'user', content: 'First question', turnIndex: 0, timestamp: T0 },
      {
        id: 'a-0',
        role: 'assistant',
        content: 'First answer',
        reasoningProcesses: {
          'r-0': { content: 'Thinking through the first answer', isReasoning: false, reasoningComplete: true },
        },
        contentSegments: [
          { type: 'reasoning', reasoningId: 'r-0', order: 0 },
          { type: 'text', content: 'First answer', order: 1 },
        ],
        turnIndex: 0,
        timestamp: T0 + 1_000,
        completedAt: T0 + 5_000,
      },
    ];

    const view = render(wrap(turn0, false));
    const foldButtonBefore = view.container.querySelector<HTMLButtonElement>('[data-turn-fold] button[aria-expanded]');
    expect(foldButtonBefore).not.toBeNull();
    expect(foldButtonBefore?.getAttribute('aria-expanded')).toBe('false');

    // Manually expand turn 0's folded work.
    act(() => {
      fireEvent.click(foldButtonBefore!);
    });
    expect(foldButtonBefore?.getAttribute('aria-expanded')).toBe('true');
    const turn0ReplyBefore = view.container.querySelector('[data-message-id="a-0"]');

    // Send a 2nd turn and stream its reply: root structure stays intact and turn 0 stays expanded.
    const u1: MessageRecord = { id: 'u-1', role: 'user', content: 'Second question', turnIndex: 1, timestamp: T0 + 60_000 };
    const a1: MessageRecord = {
      id: 'a-1',
      role: 'assistant',
      content: 'Second answer',
      contentSegments: [{ type: 'text', content: 'Second answer', order: 0 }],
      turnIndex: 1,
      timestamp: T0 + 61_000,
      isStreaming: true,
    };
    act(() => {
      view.rerender(wrap([...turn0, u1], true));
    });
    act(() => {
      view.rerender(wrap([...turn0, u1, a1], true));
    });

    const foldButtonAfter = view.container.querySelector<HTMLButtonElement>('[data-turn-fold] button[aria-expanded]');
    expect(foldButtonAfter?.getAttribute('aria-expanded')).toBe('true');
    expect(view.container.querySelector('[data-message-id="a-0"]')).toBe(turn0ReplyBefore);

    view.unmount();
  });

  it('keeps the previous turn reply DOM node mounted in place across consecutive sends', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrap = (messages: MessageRecord[], isLoading: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MessageList messages={messages} isLoading={isLoading} />
      </QueryClientProvider>
    );

    const history = makeHistory(5);
    const view = render(wrap(history, false));

    // Send 1: user message + streamed reply + settle.
    const u5: MessageRecord = { id: 'u-5', role: 'user', content: 'Send 1', turnIndex: 5, timestamp: T0 + 5 * 60_000 };
    const a5Live: MessageRecord = {
      id: 'a-5',
      role: 'assistant',
      content: 'Reply 1 streaming',
      contentSegments: [{ type: 'text', content: 'Reply 1 streaming', order: 0 }],
      turnIndex: 5,
      timestamp: T0 + 5 * 60_000 + 1_000,
      isStreaming: true,
    };
    const a5Final: MessageRecord = {
      ...a5Live,
      content: 'Reply 1 final',
      contentSegments: [{ type: 'text', content: 'Reply 1 final', order: 0 }],
      isStreaming: false,
      completedAt: T0 + 5 * 60_000 + 8_000,
    };

    act(() => { view.rerender(wrap([...history, u5], true)); });
    act(() => { view.rerender(wrap([...history, u5, a5Live], true)); });
    const reply1NodeDuringStream = view.container.querySelector('[data-message-id="a-5"]');
    expect(reply1NodeDuringStream).not.toBeNull();

    act(() => { view.rerender(wrap([...history, u5, a5Final], false)); });
    expect(view.container.querySelector('[data-message-id="a-5"]')).toBe(reply1NodeDuringStream);

    // Send 2: new turn starts and streams — previous turn's reply DOM node must stay the exact same node.
    const u6: MessageRecord = { id: 'u-6', role: 'user', content: 'Send 2', turnIndex: 6, timestamp: T0 + 6 * 60_000 };
    const a6Live: MessageRecord = {
      id: 'a-6',
      role: 'assistant',
      content: 'Reply 2 streaming',
      contentSegments: [{ type: 'text', content: 'Reply 2 streaming', order: 0 }],
      turnIndex: 6,
      timestamp: T0 + 6 * 60_000 + 1_000,
      isStreaming: true,
    };

    act(() => { view.rerender(wrap([...history, u5, a5Final, u6], true)); });
    expect(view.container.querySelector('[data-message-id="a-5"]')).toBe(reply1NodeDuringStream);

    act(() => { view.rerender(wrap([...history, u5, a5Final, u6, a6Live], true)); });
    expect(view.container.querySelector('[data-message-id="a-5"]')).toBe(reply1NodeDuringStream);
    expect(view.container.querySelector('[data-message-id="a-6"]')).not.toBeNull();

    view.unmount();
  });

  it('keeps existing reply DOM nodes mounted when an older history page is prepended after a turn', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrap = (messages: MessageRecord[], isLoading: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MessageList messages={messages} isLoading={isLoading} />
      </QueryClientProvider>
    );
    const makeRange = (startTurn: number, count: number): MessageRecord[] =>
      makeHistory(startTurn + count).slice(startTurn * 2);

    // Initial loaded tail page (turns 10..14).
    const initialHistory = makeRange(10, 5);
    const view = render(wrap(initialHistory, false));

    // Send & settle a new turn (turn 15).
    const u15: MessageRecord = { id: 'u-15', role: 'user', content: 'Turn 15', turnIndex: 15, timestamp: T0 + 15 * 60_000 };
    const a15Live: MessageRecord = {
      id: 'a-15',
      role: 'assistant',
      content: 'Reply 15 streaming',
      contentSegments: [{ type: 'text', content: 'Reply 15 streaming', order: 0 }],
      turnIndex: 15,
      timestamp: T0 + 15 * 60_000 + 1_000,
      isStreaming: true,
    };
    const a15Final: MessageRecord = {
      ...a15Live,
      content: 'Reply 15 final',
      contentSegments: [{ type: 'text', content: 'Reply 15 final', order: 0 }],
      isStreaming: false,
      completedAt: T0 + 15 * 60_000 + 8_000,
    };

    act(() => { view.rerender(wrap([...initialHistory, u15], true)); });
    act(() => { view.rerender(wrap([...initialHistory, u15, a15Live], true)); });
    act(() => { view.rerender(wrap([...initialHistory, u15, a15Final], false)); });

    const reply15Before = view.container.querySelector('[data-message-id="a-15"]');
    const reply10Before = view.container.querySelector('[data-message-id="a-10"]');
    expect(reply15Before).not.toBeNull();
    expect(reply10Before).not.toBeNull();

    // Scroll to top loads an older page (turns 5..9), prepended via `[...older, ...prev]` (olderPages.ts:314).
    const current = [...initialHistory, u15, a15Final];
    const olderPage1 = makeRange(5, 5);
    const afterPage1 = [...olderPage1, ...current];
    act(() => { view.rerender(wrap(afterPage1, false)); });

    expect(view.container.querySelector('[data-message-id="a-15"]')).toBe(reply15Before);
    expect(view.container.querySelector('[data-message-id="a-10"]')).toBe(reply10Before);
    const idsAfterPage1 = Array.from(view.container.querySelectorAll('[data-message-id]'))
      .map((el) => el.getAttribute('data-message-id'));
    expect(idsAfterPage1.slice(0, 4)).toEqual(['u-5', 'a-5', 'u-6', 'a-6']);
    expect(idsAfterPage1.slice(-2)).toEqual(['u-15', 'a-15']);

    // A second older page (turns 0..4) also preserves existing chunks in place.
    const reply5Before = view.container.querySelector('[data-message-id="a-5"]');
    const olderPage2 = makeRange(0, 5);
    act(() => { view.rerender(wrap([...olderPage2, ...afterPage1], false)); });

    expect(view.container.querySelector('[data-message-id="a-15"]')).toBe(reply15Before);
    expect(view.container.querySelector('[data-message-id="a-10"]')).toBe(reply10Before);
    expect(view.container.querySelector('[data-message-id="a-5"]')).toBe(reply5Before);

    view.unmount();
  });

  it('keeps the last turn unsettled while one of its calls is still out', () => {
    const settledWith = (call: Record<string, unknown>) => {
      const messages = makeHistory(2);
      Object.assign(messages[3], { toolCallProcesses: { 'call-1': { toolName: 'ExecuteCode', ...call } } });
      const typing = new ProseTyping();
      const { result } = renderHook(() => useMessageListChunks({
        messages, enabled: true, isLoading: false, forkDivider: null, sharedView: null, typing,
      }));
      return result.current.chunks.at(-1)?.settled;
    };
    expect(settledWith({ isInProgress: true, isComplete: false })).toBe(false);
    expect(settledWith({ isInProgress: false, isComplete: true, toolCallResult: { content: 'ok' } })).toBe(true);
  });

  it('applies holding and awaitsComputer only to the last chunk so settled history messages never dim', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const history = makeHistory(6);
    const waitingUser: MessageRecord = {
      id: 'u-6',
      role: 'user',
      content: 'Waiting on computer',
      turnIndex: 6,
      timestamp: T0 + 6 * 60_000,
    };
    const waitingReply: MessageRecord = {
      id: 'a-6',
      role: 'assistant',
      content: '',
      turnIndex: 6,
      timestamp: T0 + 6 * 60_000 + 1_000,
      isStreaming: false,
      stopped: 'computer_lost',
    };
    const view = render(
      <QueryClientProvider client={queryClient}>
        <MessageList messages={[...history, waitingUser, waitingReply]} isLoading={false} holding awaitsComputer />
      </QueryClientProvider>,
    );

    // Every earlier turn stays crisp (no resting opacity-60 class from awaitsComputer + holding).
    for (let t = 0; t < 6; t++) {
      const el = view.container.querySelector(`[data-message-id="u-${t}"]`);
      expect(el).not.toBeNull();
      expect(el?.querySelector('.opacity-60')).toBeNull();
    }
    // The final chunk still receives holding + awaitsComputer, so its waiting user message rests faint.
    const lastUser = view.container.querySelector('[data-message-id="u-6"]');
    expect(lastUser?.querySelector('.opacity-60')).not.toBeNull();
    view.unmount();
  });

  it('treats stopped: not_sent at the end of a settled chunk as having a later reply so its resend state clears', () => {
    const base: MessageRecord[] = [
      ...makeHistory(2),
      { id: 'u-2', role: 'user', content: 'Never sent', turnIndex: 2, timestamp: T0 + 2 * 60_000 },
      { id: 'a-2', role: 'assistant', content: '', turnIndex: 2, timestamp: T0 + 2 * 60_000 + 1_000, isStreaming: false, stopped: 'not_sent', postedNothing: false },
    ];
    const later: MessageRecord[] = [
      ...base,
      { id: 'u-3', role: 'user', content: 'Later turn', turnIndex: 3, timestamp: T0 + 3 * 60_000 },
      { id: 'a-3', role: 'assistant', content: 'Later answer', contentSegments: [{ type: 'text', content: 'Later answer', order: 0 }], turnIndex: 3, timestamp: T0 + 3 * 60_000 + 1_000, completedAt: T0 + 3 * 60_000 + 5_000, isStreaming: false },
    ];
    const typing = new ProseTyping();
    const { result, rerender } = renderHook(
      ({ messages }) => useMessageListChunks({
        messages, enabled: true, isLoading: false, forkDivider: null, sharedView: null, typing,
      }),
      { initialProps: { messages: base } },
    );
    expect(result.current.chunks.at(-1)?.slice.hasTailNonNotification).toBe(false);
    rerender({ messages: later });
    const chunkEndingNotSent = result.current.chunks.find((c) => c.messages.some((m) => m.id === 'a-2'));
    expect(result.current.chunks.length).toBeGreaterThan(1);
    expect(chunkEndingNotSent?.slice.hasTailNonNotification).toBe(true);
  });
});
