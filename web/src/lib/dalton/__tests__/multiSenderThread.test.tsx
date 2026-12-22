import { describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import React from 'react';
import { createTestQueryClient } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import type { ChatMessage } from '@/types/chat';
import type { User } from '@/types/api';
import { useDaltonMultiSenderView, type ActiveTurnHold } from '../multiSenderThread';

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
  it('returns undefined view and null othersTurn for single-sender threads (no captions)', () => {
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1 }),
    ];
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, messages, ME, false, false, null),
      { wrapper: wrap() },
    );
    expect(result.current.view).toBeUndefined();
    expect(result.current.othersTurn).toBeNull();
  });

  it('activates when another member sender appears in messages and pulls avatar/name from team cache', () => {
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
      () => useDaltonMultiSenderView(true, messages, ME, true, false, null),
      { wrapper: wrap(qc) },
    );
    expect(result.current.view).toBeDefined();
    expect(result.current.view?.avatars['u-colleague']).toBe('https://example.com/alice.png');
    expect(result.current.view?.names['u-colleague']).toBe('Alice Chen');
    expect(result.current.view?.lastOthersTurn).toBe(1);
    expect(result.current.othersTurn).toEqual({ userId: 'u-colleague', name: 'Alice Chen', waiting: false });
  });

  it('uses activeTurnHold (can_send: false) before messages load and clears when turn ends', () => {
    const hold: ActiveTurnHold = {
      threadId: 'th-1',
      runId: 'run-1',
      canSend: false,
      sender: { user_id: 'u-colleague', name: 'Bob Lin' },
    };
    const { result, rerender } = renderHook(
      ({ activeHold }: { activeHold: ActiveTurnHold | null }) =>
        useDaltonMultiSenderView(true, [], ME, false, false, activeHold),
      { wrapper: wrap(), initialProps: { activeHold: hold as ActiveTurnHold | null } },
    );
    expect(result.current.othersTurn).toEqual({ userId: 'u-colleague', name: 'Bob Lin', waiting: false });

    rerender({ activeHold: null });
    expect(result.current.othersTurn).toBeNull();
    expect(result.current.view).toBeUndefined();
  });

  it('does not show captions when a colleague opens a thread where only the owner spoke', () => {
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-owner', name: 'Owner' } }),
      userMsg({ turnIndex: 1, sender: { userId: 'u-owner', name: 'Owner' } }),
    ];
    const { result } = renderHook(
      () => useDaltonMultiSenderView(true, messages, ME, false, false, null, 'th-1'),
      { wrapper: wrap() },
    );
    expect(result.current.view).toBeUndefined();
    expect(result.current.othersTurn).toBeNull();
  });

  it('prefers activeTurnHold.sender over the last sender in history and ignores holds from other threads', () => {
    const messages = [
      userMsg({ turnIndex: 0, sender: { userId: 'u-me', name: 'Me' } }),
      userMsg({ turnIndex: 1, sender: { userId: 'u-alice', name: 'Alice' } }),
    ];
    const bobHold: ActiveTurnHold = {
      threadId: 'th-1',
      runId: 'run-2',
      canSend: false,
      sender: { user_id: 'u-bob', name: 'Bob' },
    };
    const { result, rerender } = renderHook(
      ({ tid }: { tid: string }) =>
        useDaltonMultiSenderView(true, messages, ME, true, false, bobHold, tid),
      { wrapper: wrap(), initialProps: { tid: 'th-1' } },
    );
    expect(result.current.othersTurn).toEqual({ userId: 'u-bob', name: 'Bob', waiting: false });

    // Moving to another thread or __default__ immediately drops the stale hold.
    rerender({ tid: '__default__' });
    expect(result.current.othersTurn?.userId).not.toBe('u-bob');
    rerender({ tid: 'th-other' });
    expect(result.current.othersTurn?.userId).not.toBe('u-bob');
  });
});
