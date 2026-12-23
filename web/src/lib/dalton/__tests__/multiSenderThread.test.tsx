import { describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import React from 'react';
import { createTestQueryClient } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import type { ChatMessage } from '@/types/chat';
import type { User } from '@/types/api';
import { bubbleSender, sharedBubble } from '@/pages/ChatAgent/session/sharedThread';
import {
  othersTurnComposerFlags,
  othersTurnNoticeWords,
  useDaltonMultiSenderView,
  type ActiveTurnHold,
} from '../multiSenderThread';
import { useActiveTurnHold } from '../useActiveTurnHold';

const wsState = vi.hoisted(() => ({
  isColleague: false,
  isUnavailable: false,
}));

vi.mock('@/pages/ChatAgent/components/dalton/TeamSharing', () => ({
  useColleagueWorkspace: () => ({
    isColleague: wsState.isColleague,
    isUnavailable: wsState.isUnavailable,
    accessLost: false,
    canComment: !wsState.isUnavailable,
    ownerName: null,
    ownerEmail: null,
  }),
}));

vi.mock('@/config/daltonAuth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/daltonAuth')>()),
  isDaltonAuth: true,
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      ...actual.useCapabilities(),
      hasCapability: (req: string) => req === 'colleague_sharing',
      isLoaded: true,
      status: 'ready' as const,
    }),
  };
});

const ME: User = { user_id: 'u-me', email: 'me@dalton.test', name: 'Me', avatar_url: null } as User;

function wrap(queryClient = createTestQueryClient()) {
  return ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

function userMsg(over: Partial<ChatMessage> & { turnIndex?: number; sender?: { userId: string; name: string | null } }): ChatMessage {
  return {
    id: `m-${Math.random()}`,
    role: 'user',
    content: 'hi',
    contentType: 'text',
    timestamp: Date.now(),
    ...over,
  } as ChatMessage;
}

describe('useDaltonMultiSenderView', () => {
  it('returns undefined view and null othersTurn for single-sender owner threads (no captions)', () => {
    wsState.isColleague = false;
    wsState.isUnavailable = false;
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1 }),
    ];
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, 'ws-own', messages, ME, false, false, null, 'th-1'),
      { wrapper: wrap() },
    );
    expect(result.current.view).toBeUndefined();
    expect(result.current.othersTurn).toBeNull();
  });

  it('activates when another member sender appears in messages and pulls avatar/name from team cache', () => {
    wsState.isColleague = false;
    wsState.isUnavailable = false;
    const qc = createTestQueryClient();
    qc.setQueryData(queryKeys.workspaces.team(), {
      members: [
        {
          user_id: 'u-colleague',
          email: 'alice@dalton.test',
          display_name: 'Alice Chen',
          avatar_url: 'https://example.com/alice.png',
          workspaces: [],
        },
      ],
    });
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1, sender: { userId: 'u-colleague', name: 'Alice Chen' } }),
    ];
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, 'ws-own', messages, ME, true, false, null, 'th-1'),
      { wrapper: wrap(qc) },
    );
    expect(result.current.view).toBeDefined();
    expect(result.current.view?.avatars['u-colleague']).toBe('https://example.com/alice.png');
    expect(result.current.view?.names['u-colleague']).toBe('Alice Chen');
    expect(result.current.view?.lastOthersTurn).toBe(1);
    expect(result.current.othersTurn).toEqual({ userId: 'u-colleague', name: 'Alice Chen', waiting: false, canSend: false });
  });

  it('uses activeTurnHold (can_send: false) before messages load and clears when turn ends', () => {
    wsState.isColleague = true;
    wsState.isUnavailable = false;
    const hold: ActiveTurnHold = {
      threadId: 'th-1',
      runId: 'run-1',
      canSend: false,
      waiting: false,
      sender: { user_id: 'u-colleague', name: 'Bob Lin' },
    };
    const { result, rerender } = renderHook(
      ({ activeHold }: { activeHold: ActiveTurnHold | null }) =>
        useDaltonMultiSenderView(true, 'ws-col', [], ME, false, false, activeHold, 'th-1'),
      { wrapper: wrap(), initialProps: { activeHold: hold as ActiveTurnHold | null } },
    );
    expect(result.current.othersTurn).toEqual({ userId: 'u-colleague', name: 'Bob Lin', waiting: false, canSend: false });

    rerender({ activeHold: null });
    expect(result.current.othersTurn).toBeNull();
  });

  it('hides captions and keeps action guards active when a colleague opens an owner-only thread without sender fields', () => {
    wsState.isColleague = true;
    wsState.isUnavailable = false;
    // Real backend replay sets `isHistory: true` and omits `sender` when only the workspace owner has spoken.
    const msg0 = userMsg({ turnIndex: 0, isHistory: true });
    const msg1 = userMsg({ turnIndex: 1, isHistory: true });
    const messages = [msg0, msg1];
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, 'ws-col', messages, ME, false, false, null, 'th-1'),
      { wrapper: wrap() },
    );
    expect(result.current.view).toBeDefined();
    expect(result.current.view?.hideCaptions).toBe(true);
    expect(bubbleSender(result.current.view!, msg0)).toBeUndefined();
    const bubble = sharedBubble(result.current.view!, msg0, 0);
    expect(bubble.canRewrite).toBe(false);
    expect(bubble.answersPause).toBe(false);
    expect(result.current.othersTurn).toBeNull();
  });

  it('lets the workspace owner send on a colleague waiting turn even without /status hold (running -> paused)', () => {
    wsState.isColleague = false;
    wsState.isUnavailable = false;
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1, sender: { userId: 'u-colleague', name: 'Alice' } }),
    ];
    // No activeTurnHold (e.g. owner opened while colleague was running and stream transitioned to pause).
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, 'ws-own', messages, ME, false, true, null, 'th-1'),
      { wrapper: wrap() },
    );
    expect(result.current.othersTurn).toEqual({
      userId: 'u-colleague',
      name: 'Alice',
      waiting: true,
      canSend: true,
    });
    expect(othersTurnComposerFlags(result.current.othersTurn, { interruptId: 'int-1' })).toEqual({
      blocksSend: false,
      showsStop: false,
      interruptDisables: false,
    });

    // Another colleague (not owner) remains locked.
    wsState.isColleague = true;
    const colleagueResult = renderHook(
      () => useDaltonMultiSenderView(true, 'ws-col', messages, ME, false, true, null, 'th-1'),
      { wrapper: wrap() },
    );
    expect(colleagueResult.result.current.othersTurn).toEqual({
      userId: 'u-colleague',
      name: 'Alice',
      waiting: true,
      canSend: false,
    });
    expect(othersTurnComposerFlags(colleagueResult.result.current.othersTurn, { interruptId: 'int-1' })).toEqual({
      blocksSend: true,
      showsStop: false,
      interruptDisables: true,
    });
  });

  it('lets the workspace owner send on a colleague waiting turn with /status hold and shows owner copy', () => {
    wsState.isColleague = false;
    wsState.isUnavailable = false;
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1, sender: { userId: 'u-colleague', name: 'Alice' } }),
    ];
    const hold: ActiveTurnHold = {
      threadId: 'th-1',
      runId: 'run-wait',
      canSend: true,
      waiting: true,
      sender: { user_id: 'u-colleague', name: 'Alice' },
    };
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, 'ws-own', messages, ME, false, true, hold, 'th-1'),
      { wrapper: wrap() },
    );
    expect(result.current.othersTurn).toEqual({
      userId: 'u-colleague',
      name: 'Alice',
      waiting: true,
      canSend: true,
    });
    const t = (key: string, opts?: Record<string, unknown>) => `${key}:${String(opts?.name ?? '')}`;
    expect(othersTurnNoticeWords(t, result.current.othersTurn!)).toBe('dalton:sharing.ownerCanEndPause:Alice');
  });

  it('prefers activeTurnHold.sender over the last sender in history and ignores holds from other threads', () => {
    wsState.isColleague = false;
    wsState.isUnavailable = false;
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1, sender: { userId: 'u-alice', name: 'Alice' } }),
    ];
    const bobHold: ActiveTurnHold = {
      threadId: 'th-1',
      runId: 'run-2',
      canSend: false,
      waiting: false,
      sender: { user_id: 'u-bob', name: 'Bob' },
    };
    const { result, rerender } = renderHook(
      ({ tid }: { tid: string }) =>
        useDaltonMultiSenderView(true, 'ws-own', messages, ME, true, false, bobHold, tid),
      { wrapper: wrap(), initialProps: { tid: 'th-1' } },
    );
    expect(result.current.othersTurn).toEqual({ userId: 'u-bob', name: 'Bob', waiting: false, canSend: false });

    // Moving to another thread or __default__ immediately drops the stale hold.
    rerender({ tid: '__default__' });
    expect(result.current.othersTurn?.userId).not.toBe('u-bob');
    rerender({ tid: 'th-other' });
    expect(result.current.othersTurn?.userId).not.toBe('u-bob');
  });
});

describe('useActiveTurnHold', () => {
  it('derives waiting from real backend shape, clears on stream end, clears across A->B->A, and clears on stop', () => {
    const { result, rerender } = renderHook(
      ({ tid, loading }: { tid: string; loading: boolean }) => useActiveTurnHold(tid, loading),
      { initialProps: { tid: 'th-1', loading: false } },
    );

    act(() => {
      result.current.recordStatus('th-1', {
        thread_id: 'th-1',
        status: 'running',
        can_reconnect: true,
        run_id: 'run-9',
        can_send: false,
        active_turn_sender: { user_id: 'u-colleague', name: 'Alice' },
      } as never);
    });
    expect(result.current.activeTurnHold).toEqual({
      threadId: 'th-1',
      runId: 'run-9',
      canSend: false,
      waiting: false,
      sender: { user_id: 'u-colleague', name: 'Alice' },
    });

    // Attach stream then finish normally -> hold clears automatically.
    rerender({ tid: 'th-1', loading: true });
    expect(result.current.activeTurnHold?.runId).toBe('run-9');
    rerender({ tid: 'th-1', loading: false });
    expect(result.current.activeTurnHold).toBeNull();

    // Switching A -> B -> A clears A's stored hold so returning to A never flashes stale data.
    act(() => {
      result.current.recordStatus('th-1', {
        thread_id: 'th-1',
        status: 'running',
        can_reconnect: true,
        run_id: 'run-10',
        can_send: false,
        active_turn_sender: { user_id: 'u-colleague', name: 'Alice' },
      } as never);
    });
    rerender({ tid: 'th-2', loading: false });
    expect(result.current.activeTurnHold).toBeNull();
    rerender({ tid: 'th-1', loading: false });
    expect(result.current.activeTurnHold).toBeNull();

    // Real backend paused turn projection: status is `running` with `can_reconnect: false`.
    act(() => {
      result.current.recordStatus('th-1', {
        thread_id: 'th-1',
        status: 'running',
        can_reconnect: false,
        run_id: 'run-11',
        can_send: true,
        active_turn_sender: { user_id: 'u-colleague', name: 'Bob' },
      } as never);
    });
    expect(result.current.activeTurnHold?.waiting).toBe(true);
    expect(result.current.activeTurnHold?.canSend).toBe(true);
    act(() => {
      result.current.clear();
    });
    expect(result.current.activeTurnHold).toBeNull();
  });
});
