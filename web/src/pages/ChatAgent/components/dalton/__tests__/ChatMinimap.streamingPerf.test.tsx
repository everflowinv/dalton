// DALTON-HOOK(perf-streaming): unit tests for incremental ChatMinimap entry caching
import { describe, it, expect, vi, afterEach } from 'vitest';
import { act, fireEvent, render } from '@testing-library/react';
import React from 'react';
import type { ChatMessage } from '@/types/chat';
import type { LiveMessages } from '../../../session/stream/liveMessages';
import * as minimapEntries from '../../minimapEntries';
import type { MessageRecord } from '../../messageList/types';
import {
  buildEntriesIncremental,
  EMPTY_MINIMAP_CACHE,
  findMinimapSplitIndex,
  sameMinimapStructure,
} from '@/lib/dalton/minimapEntriesCache';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (k: string) => k }),
}));

import ChatMinimap from '../../ChatMinimap';

const user = (id: string, content: string, extra: Record<string, unknown> = {}): MessageRecord =>
  ({ id, role: 'user', content, ...extra }) as MessageRecord;
const assistant = (id: string, content: string, extra: Record<string, unknown> = {}): MessageRecord =>
  ({ id, role: 'assistant', content, ...extra }) as MessageRecord;

function createMockStore(initial: ChatMessage[]): LiveMessages<ChatMessage[]> & { push: (next: ChatMessage[]) => void } {
  let value = initial;
  const listeners = new Set<() => void>();
  return {
    get: () => value,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    push: (next) => {
      value = next;
      for (const listener of [...listeners]) listener();
    },
  };
}

describe('minimapEntriesCache helpers', () => {
  it('treats assistant text-only updates as structurally identical and user/length changes as structural', () => {
    const u1 = user('u1', 'Question 1');
    const a1 = assistant('a1', 'Answer 1');
    const u2 = user('u2', 'Question 2');
    const a2Chunk1 = assistant('a2', 'Hello', { isStreaming: true });
    const a2Chunk2 = assistant('a2', 'Hello world', { isStreaming: true });

    expect(sameMinimapStructure([u1, a1, u2, a2Chunk1], [u1, a1, u2, a2Chunk2])).toBe(true);
    expect(sameMinimapStructure([u1, a1, u2, a2Chunk1], [u1, a1, user('u2', 'Edited'), a2Chunk1])).toBe(false);
    expect(sameMinimapStructure([u1, a1, u2], [u1, a1, u2, a2Chunk1])).toBe(false);
  });

  it('reuses settled prefix entries by reference and matches buildEntries across edge cases', () => {
    const history: MessageRecord[] = [];
    for (let t = 0; t < 50; t++) {
      history.push(user(`u${t}`, `Prompt ${t}`), assistant(`a${t}`, `Reply ${t}`));
    }
    const activeUser = user('u50', 'Active prompt');
    const frame1 = [...history, activeUser, assistant('a50', 'Chunk 1', { isStreaming: true })];
    const frame2 = [...history, activeUser, assistant('a50', 'Chunk 1 Chunk 2', { isStreaming: true })];

    expect(findMinimapSplitIndex(frame1)).toBe(100);

    const res1 = buildEntriesIncremental(frame1, true, false, EMPTY_MINIMAP_CACHE);
    const res2 = buildEntriesIncremental(frame2, true, false, res1.cache);

    expect(res1.entries).toEqual(minimapEntries.buildEntries(frame1, true));
    expect(res2.entries).toEqual(minimapEntries.buildEntries(frame2, true));
    // Every settled entry object from turns 0..49 is reused by reference.
    for (let t = 0; t < 50; t++) {
      expect(res2.entries[t]).toBe(res1.entries[t]);
    }
    expect(res2.cache).toBe(res1.cache);

    // Steering batch + failed send parity
    const steered = [
      user('u1', 'Q1'),
      assistant('a1', 'R1'),
      user('s1', 'steer 1'),
      user('f1', 'failed', { queueError: 'err' }),
      user('s2', 'steer 2'),
      assistant('a2', 'R2'),
    ];
    expect(buildEntriesIncremental(steered, false, false, EMPTY_MINIMAP_CACHE).entries).toEqual(
      minimapEntries.buildEntries(steered, false),
    );
  });
});

describe('ChatMinimap streaming performance', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('does not rebuild minimap entries on streaming assistant text chunks when no card is open', () => {
    const buildSpy = vi.spyOn(minimapEntries, 'buildEntries');
    const history: ChatMessage[] = [];
    for (let t = 0; t < 60; t++) {
      history.push(
        user(`u${t}`, `Turn ${t}`) as unknown as ChatMessage,
        assistant(`a${t}`, `Answer ${t}`) as unknown as ChatMessage,
      );
    }
    const activeUser = user('u60', 'Latest question') as unknown as ChatMessage;
    const initial = [...history, activeUser, assistant('a60', '', { isStreaming: true }) as unknown as ChatMessage];
    const store = createMockStore(initial);
    const scrollAreaRef = React.createRef<HTMLDivElement>();
    const pinTargetRef = React.createRef<null>();
    const pinToMessage = vi.fn<(id: string, behavior?: 'auto' | 'smooth', isLatest?: boolean) => void>();

    const view = render(
      <ChatMinimap
        store={store}
        scrollAreaRef={scrollAreaRef}
        turnInFlight
        pinToMessage={pinToMessage}
        pinTargetRef={pinTargetRef}
      />,
    );
    expect(view.container.querySelectorAll('.chat-minimap-tick')).toHaveLength(61);

    buildSpy.mockClear();

    // Stream 30 assistant text chunks — structure is unchanged and no card is open.
    for (let c = 1; c <= 30; c++) {
      act(() => {
        store.push([
          ...history,
          activeUser,
          assistant('a60', `Streaming text chunk ${c}`, { isStreaming: true }) as unknown as ChatMessage,
        ]);
      });
    }
    expect(buildSpy).not.toHaveBeenCalled();

    // Hovering the latest tick opens the preview card and immediately shows the latest streamed text;
    // subsequent chunks only pass the 2-message tail turn to buildEntries, not all 122 messages.
    const ticks = view.container.querySelectorAll<HTMLButtonElement>('.chat-minimap-tick');
    act(() => {
      fireEvent.mouseEnter(ticks[ticks.length - 1]);
    });
    expect(view.container.querySelector('.chat-minimap-card-reply')?.textContent).toContain('Streaming text chunk 30');

    buildSpy.mockClear();
    act(() => {
      store.push([
        ...history,
        activeUser,
        assistant('a60', 'Streaming text chunk 31', { isStreaming: true }) as unknown as ChatMessage,
      ]);
    });
    expect(buildSpy).toHaveBeenCalledTimes(1);
    expect(buildSpy.mock.calls[0][0]).toHaveLength(2);
    expect(view.container.querySelector('.chat-minimap-card-reply')?.textContent).toContain('Streaming text chunk 31');

    view.unmount();
  });
});
