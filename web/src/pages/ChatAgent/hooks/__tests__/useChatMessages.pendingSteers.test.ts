/**
 * The steers a run left waiting on the server (`pending_steers` on the status)
 * have no other record until a turn reads them, so each load draws them as
 * queued bubbles. A bubble this view already shows under a listed key becomes
 * the status's copy rather than a second one, and during a live run they go
 * below the reply it is writing, since the run reads them after it.
 *
 * Real hook internals; only the api module (the transport) is mocked.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { Mock } from 'vitest';
import { act, waitFor } from '@testing-library/react';
import { renderHookWithProviders } from '@/test/utils';
import { settleMountEffect, threadStatus } from './chatHookHarness';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (k: string) => k }),
}));

vi.mock('@/lib/supabase', () => ({ supabase: null }));

vi.mock('../utils/threadStorage', () => ({
  getStoredThreadId: vi.fn().mockReturnValue(null),
  setStoredThreadId: vi.fn(),
  removeStoredThreadId: vi.fn(),
}));

vi.mock('../../utils/api', async () => (await import('./chatHookHarness')).apiMockModule());

import { cancelWorkflow, getWorkflowStatus, reconnectToWorkflowStream, replayThreadHistory, sendChatMessageStream, sendSteerNow, takeBackSteer } from '../../utils/api';
import { useChatMessages } from '../useChatMessages';
import type { MessageRecord } from '../utils/types';

const mockStatus = getWorkflowStatus as Mock;
const mockReconnect = reconnectToWorkflowStream as Mock;
const mockReplay = replayThreadHistory as Mock;
const mockSendStream = sendChatMessageStream as Mock;

type Emit = (e: Record<string, unknown>) => void;

const chunk = (content: string, extra: Record<string, unknown> = {}) => ({
  event: 'message_chunk', role: 'assistant', agent: 'main', content_type: 'text', content, ...extra,
});

const flush = () => new Promise((r) => setTimeout(r, 0));

/** Turns 0 and 1 as the replay has them. */
const twoTurns = async (_tid: string, onEvent: Emit) => {
  onEvent({ event: 'user_message', turn_index: 0, content: 'question 0', run_id: 'run-0' });
  onEvent({ ...chunk('answer 0'), turn_index: 0 });
  onEvent({ event: 'user_message', turn_index: 1, content: 'question 1', run_id: 'run-1' });
  onEvent({ ...chunk('answer 1'), turn_index: 1 });
  onEvent({ event: 'replay_done', thread_id: 'th-1' });
};

async function mount(status: ReturnType<typeof threadStatus>) {
  mockReplay.mockImplementation(twoTurns);
  mockStatus.mockResolvedValue(status);
  const hook = renderHookWithProviders(() => useChatMessages('ws', 'th-1'));
  await settleMountEffect();
  await waitFor(() => expect(hook.result.current.isLoadingHistory).toBe(false));
  return hook;
}

type Hook = Awaited<ReturnType<typeof mount>>;

const messages = (hook: Hook) => hook.result.current.liveMessages.get() as MessageRecord[];

/** Each message as role and words, in screen order. */
const transcript = (hook: Hook) => messages(hook).map((m) => `${m.role}: ${String(m.content ?? '')}`);

const steerBubbles = (hook: Hook) => messages(hook).filter((m) => m.role === 'user' && m.steering);

const waiting = [
  { content: 'also check MSFT', request_key: 'rk-1', timestamp: 1_700_000_000 },
  { content: 'and GOOG', request_key: 'rk-2', timestamp: 1_700_000_001 },
];

describe('useChatMessages — pending_steers on the status', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('draws the steers an ended run left as queued bubbles under its latest turn, oldest first', async () => {
    const hook = await mount(threadStatus({
      can_reconnect: false, status: 'error', latest_turn_index: 1, pending_steers: waiting,
    }));

    await waitFor(() => expect(steerBubbles(hook)).toHaveLength(2));
    expect(transcript(hook)).toEqual([
      'user: question 0', 'assistant: answer 0', 'user: question 1', 'assistant: answer 1',
      'user: also check MSFT', 'user: and GOOG',
    ]);
    const [first, second] = steerBubbles(hook);
    expect(first).toMatchObject({
      id: 'pending-steer-rk-1', isHistory: true, steering: true, requestKey: 'rk-1', turnIndex: 1,
    });
    expect(first.timestamp).toEqual(new Date(1_700_000_000 * 1000));
    expect(second).toMatchObject({ id: 'pending-steer-rk-2', requestKey: 'rk-2', turnIndex: 1 });
  });

  it('draws the cards one was sent with', async () => {
    const card = { widget_type: 'chat.mcp_app', widget_id: 'w1', label: 'Draw', captured_at: '', text: 'note', data: {} };
    const hook = await mount(threadStatus({
      can_reconnect: false, status: 'error', latest_turn_index: 1,
      pending_steers: [{ content: '', request_key: 'rk-1', widget_contexts: [card] }],
    }));

    await waitFor(() => expect(steerBubbles(hook)).toHaveLength(1));
    expect(steerBubbles(hook)[0].widgetSnapshots).toEqual([card]);
  });

  it('skips an entry with no words', async () => {
    const hook = await mount(threadStatus({
      can_reconnect: false, status: 'error', latest_turn_index: 1,
      pending_steers: [{ content: '', request_key: 'rk-0' }, waiting[0]],
    }));

    await waitFor(() => expect(steerBubbles(hook)).toHaveLength(1));
    expect(steerBubbles(hook)[0].requestKey).toBe('rk-1');
  });

  it('puts them below the reply a live run is writing, not above it', async () => {
    mockReconnect.mockImplementation((_tid: string, _rid: string, _cursor: unknown, onEvent: Emit, signal: AbortSignal) =>
      new Promise((resolve) => {
        onEvent({ ...chunk('writing the reply'), turn_index: 1, _eventId: 1 });
        onEvent({ event: 'caught_up' });
        signal.addEventListener('abort', () => resolve({ disconnected: false, aborted: true }), { once: true });
      }));
    mockReplay.mockImplementation(async (_tid: string, onEvent: Emit) => {
      onEvent({ event: 'user_message', turn_index: 0, content: 'question 0', run_id: 'run-0' });
      onEvent({ ...chunk('answer 0'), turn_index: 0 });
      onEvent({ event: 'user_message', turn_index: 1, content: 'question 1', run_id: 'run-1' });
      onEvent({ event: 'replay_done', thread_id: 'th-1' });
    });
    mockStatus.mockResolvedValue(threadStatus({
      can_reconnect: true, status: 'running', run_id: 'run-1', latest_turn_index: 1, pending_steers: [waiting[0]],
    }));
    const hook = renderHookWithProviders(() => useChatMessages('ws', 'th-1'));
    await settleMountEffect();
    await waitFor(() => expect(mockReconnect).toHaveBeenCalled());
    await waitFor(() => expect(transcript(hook)).toContain('assistant: writing the reply'));

    const order = transcript(hook);
    expect(order.indexOf('user: also check MSFT')).toBeGreaterThan(order.indexOf('assistant: writing the reply'));
    expect(steerBubbles(hook)).toHaveLength(1);
    hook.unmount();
  });

  it('turns this view\'s own copy of a listed steer into the status\'s, and draws no second one', async () => {
    const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
    let steerKey = '';
    let finishTurn: (r: unknown) => void = () => {};
    mockSendStream.mockImplementation(async (_msg: string, _ws: string, _tid: string | null,
      opts: { onEvent: Emit; requestKey: string; steerOnly?: boolean }) => {
      if (opts.steerOnly) {
        steerKey = opts.requestKey;
        opts.onEvent({ event: 'steering_accepted', position: 1 });
        return { disconnected: false };
      }
      opts.onEvent({ event: 'metadata', thread_id: 'th-1', run_id: 'run-2', _eventId: 1 });
      return new Promise((resolve) => { finishTurn = resolve; });
    });
    await act(async () => {
      void hook.result.current.handleSendMessage('question 2');
      await flush();
    });
    await waitFor(() => expect(hook.result.current.isLoading).toBe(true));
    await act(async () => {
      await hook.result.current.handleSendMessage('also check MSFT');
    });
    expect(steerKey).not.toBe('');
    expect(steerBubbles(hook)).toHaveLength(1);
    expect(steerBubbles(hook)[0].isHistory).toBeFalsy();

    // The run errors before reading the steer; the server keeps it for the
    // next turn and the reload the dropped stream asks for lists it.
    mockStatus.mockResolvedValue(threadStatus({
      can_reconnect: false, status: 'error', latest_turn_index: 2,
      pending_steers: [{ content: 'also check MSFT', request_key: steerKey, timestamp: 1_700_000_000 }],
    }));
    const statusCalls = mockStatus.mock.calls.length;
    await act(async () => {
      finishTurn({ disconnected: true });
      await flush();
    });
    await waitFor(() => expect(mockStatus.mock.calls.length).toBeGreaterThan(statusCalls));
    await waitFor(() => expect(hook.result.current.isLoadingHistory).toBe(false));
    await waitFor(() => expect(steerBubbles(hook).every((m) => m.isHistory)).toBe(true));

    const copies = messages(hook).filter((m) => m.role === 'user' && m.content === 'also check MSFT');
    expect(copies).toHaveLength(1);
    expect(copies[0]).toMatchObject({ requestKey: steerKey, steering: true, isHistory: true });
  });

  // DALTON-HOOK(chat-large-upload): verify steering_accepted normalizes server attachment metadata,
  // preserves caller-owned blob fields, and carries file-only steers through pending_steers & history replay.
  it('normalizes steering_accepted attachment metadata while preserving caller blob fields, including file-only uploads', async () => {
    const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
    let steerKey = '';
    let finishTurn: (r: unknown) => void = () => {};
    mockSendStream.mockImplementation(async (_msg: string, _ws: string, _tid: string | null,
      opts: { onEvent: Emit; requestKey: string; steerOnly?: boolean }) => {
      if (opts.steerOnly) {
        steerKey = opts.requestKey;
        opts.onEvent({
          event: 'steering_accepted',
          position: 1,
          attachments: [
            {
              filename: 'deck_50m.pdf',
              type: 'pdf',
              mime_type: 'application/pdf',
              size: 52_428_800,
              status: 'uploaded',
              upload_id: 'up-50m-pdf',
            },
          ],
        });
        return { disconnected: false };
      }
      opts.onEvent({ event: 'metadata', thread_id: 'th-1', run_id: 'run-2', _eventId: 1 });
      return new Promise((resolve) => { finishTurn = resolve; });
    });

    await act(async () => {
      void hook.result.current.handleSendMessage('question 2');
      await flush();
    });
    await waitFor(() => expect(hook.result.current.isLoading).toBe(true));

    const localFile = new File(['%PDF-1.7'], 'deck_50m.pdf', { type: 'application/pdf' });
    const inlineThumb = new File(['png'], 'thumb.png', { type: 'image/png' });
    await act(async () => {
      await hook.result.current.handleSendMessage(
        '',
        [{ type: 'chat_upload', upload_id: 'up-50m-pdf', name: 'deck_50m.pdf', mime_type: 'application/pdf', size: 52_428_800 }],
        [
          { file: localFile, name: 'deck_50m.pdf', type: 'application/pdf', size: 52_428_800, dataUrl: 'blob:local-pdf', upload_id: 'up-50m-pdf' },
          { file: inlineThumb, type: 'image/png', dataUrl: 'data:image/png;base64,AAAA' },
        ],
      );
    });

    expect(steerKey).not.toBe('');
    const acceptedSteers = steerBubbles(hook);
    expect(acceptedSteers).toHaveLength(1);
    expect(acceptedSteers[0].content).toBe('');
    expect(acceptedSteers[0].attachments).toEqual([
      expect.objectContaining({
        name: 'deck_50m.pdf',
        type: 'pdf',
        mime_type: 'application/pdf',
        size: 52_428_800,
        status: 'uploaded',
        upload_id: 'up-50m-pdf',
        dataUrl: 'blob:local-pdf',
        file: localFile,
      }),
      expect.objectContaining({
        name: 'thumb.png',
        type: 'image/png',
        dataUrl: 'data:image/png;base64,AAAA',
        file: inlineThumb,
      }),
    ]);

    // If the run ends with error leaving the file-only steer in pending_steers on another tab's status,
    // a fresh mount renders the parked file-only steer with normalized attachments.
    await act(async () => {
      finishTurn({ disconnected: false });
      await flush();
    });
    hook.unmount();

    const reloaded = await mount(threadStatus({
      can_reconnect: false,
      status: 'error',
      latest_turn_index: 1,
      pending_steers: [{
        content: '',
        request_key: steerKey,
        timestamp: 1_700_000_010,
        attachments: [{
          name: 'deck_50m.pdf',
          type: 'pdf',
          mime_type: 'application/pdf',
          size: 52_428_800,
          upload_id: 'up-50m-pdf',
        }],
      }],
    }));
    await waitFor(() => expect(steerBubbles(reloaded)).toHaveLength(1));
    expect(steerBubbles(reloaded)[0]).toMatchObject({
      content: '',
      requestKey: steerKey,
      attachments: [{
        name: 'deck_50m.pdf',
        type: 'pdf',
        mime_type: 'application/pdf',
        size: 52_428_800,
        upload_id: 'up-50m-pdf',
      }],
    });
    reloaded.unmount();
  });

  describe('messages queued for after the turn', () => {
    const queued = { content: 'then GOOG', request_key: 'rk-q', timestamp: 1_699_999_999, next_turn: true };
    const listed = (hook: Hook) => hook.result.current.queuedTurns.map((q) => q.content);
    const withQueue = () => mount(threadStatus({
      can_reconnect: false, status: 'error', latest_turn_index: 1, pending_steers: [queued, waiting[0]],
    }));

    it('are listed apart from the transcript, which keeps the steers', async () => {
      const hook = await withQueue();
      await waitFor(() => expect(listed(hook)).toEqual(['then GOOG']));
      expect(steerBubbles(hook).map((m) => m.content)).toEqual(['also check MSFT']);
    });

    it('go back to the composer on Edit', async () => {
      const hook = await withQueue();
      (takeBackSteer as Mock).mockResolvedValueOnce(queued);
      await act(async () => { await hook.result.current.editQueued('rk-q'); });
      expect(listed(hook)).toEqual([]);
      expect(hook.result.current.returnedSteering).toBe('then GOOG');
    });

    it('leave the tray with nothing done when a turn or another tab already has them', async () => {
      const hook = await withQueue();
      (takeBackSteer as Mock).mockResolvedValueOnce(null);
      await act(async () => { await hook.result.current.editQueued('rk-q'); });
      expect(listed(hook)).toEqual([]);
      expect(hook.result.current.returnedSteering).toBeNull();
    });

    it('stay when the request to take them back fails', async () => {
      const hook = await withQueue();
      (takeBackSteer as Mock).mockRejectedValueOnce(new Error('offline'));
      await act(async () => { await hook.result.current.editQueued('rk-q').catch(() => {}); });
      expect(listed(hook)).toEqual(['then GOOG']);
    });

    it('are gone on Cancel, with nothing put in the composer', async () => {
      const hook = await withQueue();
      (takeBackSteer as Mock).mockResolvedValueOnce(queued);
      await act(async () => { await hook.result.current.cancelQueued('rk-q'); });
      expect(listed(hook)).toEqual([]);
      expect(hook.result.current.returnedSteering).toBeNull();
      expect(hook.result.current.returnedDraft).toBeNull();
    });

    it('join the transcript as a steer when sent now', async () => {
      const hook = await withQueue();
      (sendSteerNow as Mock).mockResolvedValueOnce(true);
      await act(async () => { await hook.result.current.sendQueuedNow('rk-q'); });
      expect(listed(hook)).toEqual([]);
      expect(steerBubbles(hook).at(-1)).toMatchObject({ content: 'then GOOG', requestKey: 'rk-q', steerAccepted: true });
    });

    /** A turn running in this tab, which answers a queued send as `answer`
     *  does. `turn` emits on its stream. */
    let turn: Emit = () => {};
    const running = async (answer: (emit: Emit) => { disconnected: boolean }) => {
      const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
      mockSendStream.mockImplementation(async (_msg: string, _ws: string, _tid: string | null,
        opts: { onEvent: Emit; steerOnly?: boolean; nextTurn?: boolean }) => {
        if (opts.steerOnly) {
          expect(opts.nextTurn).toBe(true);
          return answer(opts.onEvent);
        }
        turn = opts.onEvent;
        turn({ event: 'metadata', thread_id: 'th-1', run_id: 'run-2', _eventId: 1 });
        return new Promise(() => {});
      });
      await act(async () => {
        void hook.result.current.handleSendMessage('question 2');
        await flush();
      });
      await waitFor(() => expect(hook.result.current.isLoading).toBe(true));
      await act(async () => {
        await hook.result.current.handleSendMessage('then GOOG', null, null, { nextTurn: true });
      });
      return hook;
    };

    it('are listed as they are sent, and never drawn in the running turn', async () => {
      const hook = await running((emit) => {
        emit({ event: 'steering_accepted', position: 1, next_turn: true });
        return { disconnected: false };
      });
      expect(hook.result.current.queuedTurns).toMatchObject([{ content: 'then GOOG', heldAt: expect.any(Number) }]);
      expect(transcript(hook)).not.toContain('user: then GOOG');
    });

    const taken = (emit: Emit) => {
      emit({ event: 'steering_accepted', position: 1, next_turn: true });
      return { disconnected: false };
    };

    it('are two messages when they have the same words', async () => {
      const hook = await running(() => ({ disconnected: false }));
      mockSendStream.mockImplementation(() => new Promise(() => {}));
      await act(async () => {
        void hook.result.current.handleSendMessage('analyze', null, null, { nextTurn: true });
        void hook.result.current.handleSendMessage('analyze', null, null, { nextTurn: true });
        await flush();
      });
      expect(listed(hook)).toEqual(['analyze', 'analyze']);
    });

    it('are listed through a compaction of the running turn', async () => {
      const hook = await running(taken);
      act(() => hook.result.current.setIsCompacting('auto'));
      await act(async () => { await hook.result.current.handleSendMessage('and AMZN', null, null, { nextTurn: true }); });
      expect(listed(hook)).toEqual(['then GOOG', 'and AMZN']);
    });

    it('wait in order behind a send only this tab holds, through a compaction too', async () => {
      const hook = await running(taken);
      // DALTON-HOOK(chat-large-upload): a file rides a steer here; a card beside a picked skill still needs its own turn
      const file = (id: string) => [{ type: 'widget', text: id }, { type: 'skills', name: 'dcf' }];
      await act(async () => { await hook.result.current.handleSendMessage('analyze', file('a'), null); });
      act(() => hook.result.current.setIsCompacting('summarize'));
      await act(async () => {
        await hook.result.current.handleSendMessage('analyze', file('b'), null, { nextTurn: true });
        await hook.result.current.handleSendMessage('analyze', file('c'), null, { nextTurn: true });
      });
      const parked = steerBubbles(hook);
      expect(parked.map((m) => m.content)).toEqual(['analyze', 'analyze', 'analyze']);
      expect(new Set(parked.map((m) => m.requestKey)).size).toBe(3);
    });

    it('settle as sent when the turn reads one before its own send answers', async () => {
      let fail: (e: Error) => void = () => {};
      const hook = await running(taken);
      mockSendStream.mockImplementation(() => new Promise((_, reject) => { fail = reject; }));
      await act(async () => {
        void hook.result.current.handleSendMessage('and AMZN', null, null, { nextTurn: true });
        await flush();
      });
      const { requestKey } = hook.result.current.queuedTurns.at(-1)!;
      await act(async () => {
        turn({ event: 'steering_delivered', messages: [{ content: 'and AMZN', request_key: requestKey }], _eventId: 2 });
        fail(new Error('dropped'));
        await flush();
      });
      expect(listed(hook)).toEqual(['then GOOG']);
      expect(transcript(hook).filter((m) => m === 'user: and AMZN')).toHaveLength(1);
      expect(hook.result.current.returnedSteering).toBeNull();
    });

    it('are a steer where the server queued nothing', async () => {
      const hook = await running((emit) => {
        emit({ event: 'steering_accepted', position: 1 });
        return { disconnected: false };
      });
      expect(listed(hook)).toEqual([]);
      expect(steerBubbles(hook).map((m) => m.content)).toEqual(['then GOOG']);
    });

    it('go back to the composer when the send ends with no answer', async () => {
      const hook = await running(() => ({ disconnected: false }));
      expect(listed(hook)).toEqual([]);
      expect(hook.result.current.returnedSteering).toBe('then GOOG');
    });

    it('keep their key when sent again after no answer, and only then', async () => {
      const hook = await running(taken);
      const keys: string[] = [];
      const send = async (text: string, status?: number) => {
        mockSendStream.mockImplementationOnce(async (_m: string, _w: string, _t: string | null, opts: { requestKey: string }) => {
          keys.push(opts.requestKey);
          throw Object.assign(new Error('lost'), status ? { status } : {});
        });
        await act(async () => { await hook.result.current.handleSendMessage(text, null, null, { nextTurn: true }); });
      };
      await send('no answer');
      await send('no answer');
      await send('refused', 422);
      await send('refused', 422);
      expect(keys[1]).toBe(keys[0]);
      expect(keys[3]).not.toBe(keys[2]);
    });

    it('come back from a stop in the order they were sent, among the steers', async () => {
      const hook = await running(taken);
      const [{ requestKey }] = hook.result.current.queuedTurns;
      (cancelWorkflow as Mock).mockResolvedValueOnce({
        cancelled: true, message: '',
        returned_steers: [{ content: 'then GOOG', request_key: requestKey, next_turn: true }, waiting[0]],
      });
      await act(async () => { await hook.result.current.stopWorkflow(); });
      expect(hook.result.current.returnedSteering).toMatch(/then GOOG\s+also check MSFT/);
    });

    it('are drawn once when the turn reads them before Send now answers', async () => {
      const hook = await running((emit) => {
        emit({ event: 'steering_accepted', position: 1, next_turn: true });
        return { disconnected: false };
      });
      const [{ requestKey }] = hook.result.current.queuedTurns;
      (sendSteerNow as Mock).mockImplementationOnce(async () => {
        turn({ event: 'steering_delivered', messages: [{ content: 'then GOOG', request_key: requestKey }], _eventId: 2 });
        return true;
      });
      await act(async () => { await hook.result.current.sendQueuedNow(requestKey); });
      expect(listed(hook)).toEqual([]);
      expect(transcript(hook).filter((m) => m === 'user: then GOOG')).toHaveLength(1);
      expect(steerBubbles(hook)).toEqual([]);
    });

    it('wait in the tray when they meet a turn this view had yet to see', async () => {
      const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
      const reads = mockStatus.mock.calls.length;
      mockSendStream.mockImplementation(async (_m: string, _w: string, _t: string | null, opts: { onEvent: Emit; requestKey: string }) => {
        mockStatus.mockResolvedValue(threadStatus({
          can_reconnect: false, status: 'completed', latest_turn_index: 1,
          pending_steers: [{ ...queued, request_key: opts.requestKey }],
        }));
        opts.onEvent({ event: 'steering_accepted', position: 1, next_turn: true });
        return { disconnected: false };
      });
      await act(async () => { await hook.result.current.handleSendMessage('then GOOG', null, null, { nextTurn: true }); });
      await waitFor(() => expect(mockStatus.mock.calls.length).toBeGreaterThan(reads));
      await waitFor(() => expect(hook.result.current.isLoadingHistory).toBe(false));
      expect(listed(hook)).toEqual(['then GOOG']);
      expect(transcript(hook)).toEqual(['user: question 0', 'assistant: answer 0', 'user: question 1', 'assistant: answer 1']);
    });

    it('go back to the composer when the server refuses them', async () => {
      const hook = await running(() => { throw Object.assign(new Error('nope'), { status: 422 }); });
      expect(listed(hook)).toEqual([]);
      expect(hook.result.current.returnedSteering).toBe('then GOOG');
      expect(hook.result.current.messageError).not.toBeNull();
    });

    // DALTON-HOOK(composer-drafts): queued sends wire onAccepted / onReturnedUnsent / not_running handoff / retry key reuse
    it('fires onAccepted once on steering_accepted and on duplicate_request, clearing chart screenshot for the next send', async () => {
      const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
      let chartImage: string | null = 'data:image/png;base64,AAA=';
      const contextsSent: Array<Record<string, unknown>[] | null | undefined> = [];
      let steerCalls = 0;
      mockSendStream.mockImplementation(async (_m: string, _w: string, _t: string | null, opts: { onEvent: Emit; steerOnly?: boolean; additionalContext?: Record<string, unknown>[] | null }) => {
        contextsSent.push(opts.additionalContext);
        if (opts.steerOnly) {
          steerCalls += 1;
          if (steerCalls === 1) {
            opts.onEvent({ event: 'steering_accepted', position: 1, next_turn: true });
            // Emitting a second acceptance frame must not invoke onAccepted twice.
            opts.onEvent({ event: 'steering_accepted', position: 1, next_turn: true });
            return { disconnected: false };
          }
          throw Object.assign(new Error('duplicate'), {
            status: 409,
            errorInfo: { code: 'duplicate_request', run_id: 'run-1', steered: false },
          });
        }
        opts.onEvent({ event: 'metadata', thread_id: 'th-1', run_id: 'run-2', _eventId: 1 });
        return new Promise(() => {});
      });
      await act(async () => {
        void hook.result.current.handleSendMessage('look at chart', null, null);
        await flush();
      });
      await waitFor(() => expect(hook.result.current.isLoading).toBe(true));

      const onAccepted1 = vi.fn(() => { chartImage = null; });
      const firstCtx = chartImage ? [{ type: 'image', data: chartImage }] : null;
      let outcome1 = false;
      await act(async () => {
        outcome1 = await hook.result.current.handleSendMessage('queued chart', firstCtx, null, {
          nextTurn: true,
          onAccepted: onAccepted1,
        });
      });
      expect(outcome1).toBe(true);
      expect(onAccepted1).toHaveBeenCalledTimes(1);
      expect(chartImage).toBeNull();

      const onAccepted2 = vi.fn();
      const nextCtx = chartImage ? [{ type: 'image', data: chartImage }] : null;
      let outcome2 = false;
      await act(async () => {
        outcome2 = await hook.result.current.handleSendMessage('next message', nextCtx, null, {
          nextTurn: true,
          onAccepted: onAccepted2,
        });
      });
      expect(outcome2).toBe(true);
      expect(onAccepted2).toHaveBeenCalledTimes(1);
      expect(contextsSent[2]).toBeNull();
      hook.unmount();
    });

    it('keeps the queued draft unsettled across 409 not_running until the parked plain send settles', async () => {
      const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
      let finishFirstTurn: (r: { disconnected: boolean }) => void = () => {};
      let callCount = 0;
      mockSendStream.mockImplementation(async (_m: string, _w: string, _t: string | null, opts: { onEvent: Emit; steerOnly?: boolean }) => {
        callCount += 1;
        if (callCount === 1) {
          opts.onEvent({ event: 'metadata', thread_id: 'th-1', run_id: 'run-2', _eventId: 1 });
          return new Promise<{ disconnected: boolean }>((resolve) => { finishFirstTurn = resolve; });
        }
        if (opts.steerOnly) {
          throw Object.assign(new Error('not running'), {
            status: 409,
            errorInfo: { code: 'not_running' },
          });
        }
        opts.onEvent({ event: 'metadata', run_id: 'run-3', thread_id: 'th-1', turn_index: 2 });
        return { disconnected: false };
      });

      await act(async () => {
        void hook.result.current.handleSendMessage('first', null, null);
        await flush();
      });
      await waitFor(() => expect(hook.result.current.isLoading).toBe(true));

      const onAccepted = vi.fn();
      const onReturnedUnsent = vi.fn();
      let settled: boolean | null = null;
      let queuedPromise!: Promise<boolean>;
      await act(async () => {
        queuedPromise = hook.result.current.handleSendMessage('queued-not-running', null, null, {
          nextTurn: true,
          onAccepted,
          onReturnedUnsent,
        }).then((v) => { settled = v; return v; });
        await flush();
      });

      // Still parked behind the finishing turn: draft copy must remain alive (no accept, no return, unresolved outcome).
      expect(settled).toBeNull();
      expect(onAccepted).not.toHaveBeenCalled();
      expect(onReturnedUnsent).not.toHaveBeenCalled();

      await act(async () => {
        finishFirstTurn({ disconnected: false });
        await flush();
      });
      await waitFor(() => expect(settled).toBe(true));
      await queuedPromise;
      expect(onAccepted).toHaveBeenCalledTimes(1);
      expect(onReturnedUnsent).not.toHaveBeenCalled();
      hook.unmount();
    });

    it('returns draft text, attachments, and cards exactly once on explicit refusal and on stop', async () => {
      const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
      const csv = new File(['a,b'], 'data.csv', { type: 'text/csv' });
      const card = { widget_type: 'chat.mcp_app', widget_id: 'w1', label: 'Card', captured_at: '', text: 'note', data: {} };
      const draft = {
        text: 'refused text',
        files: [{ file: csv, type: 'text/csv', attachmentId: 'att-1' }],
        mentions: [],
        commands: [],
        widgetSnapshots: [card],
      };

      mockSendStream.mockImplementation(async (_m: string, _w: string, _t: string | null, opts: { steerOnly?: boolean }) => {
        if (opts.steerOnly) throw Object.assign(new Error('nope'), { status: 422 });
        return new Promise(() => {});
      });
      await act(async () => {
        void hook.result.current.handleSendMessage('running', null, null);
        await flush();
      });

      const onAccepted = vi.fn();
      const onReturnedUnsent = vi.fn();
      let outcome = true;
      await act(async () => {
        outcome = await hook.result.current.handleSendMessage('refused text', null, null, {
          nextTurn: true,
          draft,
          widgetSnapshots: [card],
          onAccepted,
          onReturnedUnsent,
        });
      });

      expect(outcome).toBe(false);
      expect(onAccepted).not.toHaveBeenCalled();
      expect(onReturnedUnsent).toHaveBeenCalledTimes(1);
      expect(hook.result.current.returnedSteering).toBeNull();
      expect(hook.result.current.returnedDraft?.text).toBe('refused text');
      expect(hook.result.current.returnedDraft?.files).toHaveLength(1);
      expect(hook.result.current.returnedDraft?.widgetSnapshots).toEqual([card]);

      // Stop race: server returns not_running after stopWorkflow; cancel's returned_steers must not duplicate the text.
      act(() => hook.result.current.clearReturnedDraft());
      let failStopped!: (e: Error) => void;
      let stoppedKey = '';
      mockSendStream.mockImplementationOnce(async (_m: string, _w: string, _t: string | null, opts: { requestKey: string }) => {
        stoppedKey = opts.requestKey;
        return new Promise((_, reject) => { failStopped = reject; });
      });
      const stopDraft = { ...draft, text: 'stopped text' };
      const onAcceptedStop = vi.fn();
      const onReturnedStop = vi.fn();
      let stopPromise!: Promise<boolean>;
      await act(async () => {
        stopPromise = hook.result.current.handleSendMessage('stopped text', null, null, {
          nextTurn: true,
          draft: stopDraft,
          widgetSnapshots: [card],
          onAccepted: onAcceptedStop,
          onReturnedUnsent: onReturnedStop,
        });
        await flush();
      });
      let stopOutcome = true;
      await act(async () => {
        const stopDone = hook.result.current.stopWorkflow();
        failStopped(Object.assign(new Error('not running'), { status: 409, errorInfo: { code: 'not_running' } }));
        stopOutcome = await stopPromise;
        await stopDone;
      });

      expect(stopOutcome).toBe(false);
      expect(onAcceptedStop).not.toHaveBeenCalled();
      expect(onReturnedStop).toHaveBeenCalledTimes(1);
      expect(hook.result.current.returnedSteering).toBeNull();
      expect(hook.result.current.returnedDraft?.text).toBe('stopped text');
      expect(hook.result.current.returnedDraft?.files).toHaveLength(1);
      expect(hook.result.current.returnedDraft?.widgetSnapshots).toEqual([card]);
      expect(stoppedKey).toBeTruthy();
    });

    it('reuses the same requestKey when retrying after a lost ack even after status sync lists the queued turn', async () => {
      const hook = await mount(threadStatus({ can_reconnect: false, status: 'completed', latest_turn_index: 1 }));
      let finishTurn: (r: { disconnected: boolean }) => void = () => {};
      const sentKeys: string[] = [];
      mockSendStream.mockImplementation(async (_m: string, _w: string, _t: string | null, opts: { onEvent: Emit; requestKey: string; steerOnly?: boolean }) => {
        if (!opts.steerOnly) {
          opts.onEvent({ event: 'metadata', thread_id: 'th-1', run_id: 'run-2', _eventId: 1 });
          return new Promise<{ disconnected: boolean }>((resolve) => { finishTurn = resolve; });
        }
        sentKeys.push(opts.requestKey);
        if (sentKeys.length === 1) {
          // Simulate a retryable SSE error frame (status_code 503) — confirmation lost before steering_accepted.
          opts.onEvent({ event: 'error', error: 'temporary storage error', status_code: 503, error_type: 'transient_error' });
          return { disconnected: false };
        }
        // Retry with the same key hits duplicate_request on the server.
        throw Object.assign(new Error('duplicate'), {
          status: 409,
          errorInfo: { code: 'duplicate_request', run_id: 'run-2', steered: false },
        });
      });

      await act(async () => {
        void hook.result.current.handleSendMessage('running', null, null);
        await flush();
      });
      await waitFor(() => expect(hook.result.current.isLoading).toBe(true));

      const onAccepted1 = vi.fn();
      const onReturned1 = vi.fn();
      let firstResult = true;
      await act(async () => {
        firstResult = await hook.result.current.handleSendMessage('lost ack msg', null, null, {
          nextTurn: true,
          onAccepted: onAccepted1,
          onReturnedUnsent: onReturned1,
        });
      });
      expect(firstResult).toBe(false);
      expect(onReturned1).toHaveBeenCalledTimes(1);
      expect(onAccepted1).not.toHaveBeenCalled();

      // Reload sees the server had already committed the queued turn, while the live run stays active.
      mockReconnect.mockImplementation((_tid: string, _rid: string, _cursor: unknown, onEvent: Emit, signal: AbortSignal) =>
        new Promise((resolve) => {
          onEvent({ event: 'caught_up' });
          signal.addEventListener('abort', () => resolve({ disconnected: false, aborted: true }), { once: true });
        }));
      mockStatus.mockResolvedValue(threadStatus({
        can_reconnect: true,
        status: 'running',
        run_id: 'run-2',
        latest_turn_index: 1,
        pending_steers: [{ content: 'lost ack msg', request_key: sentKeys[0], next_turn: true }],
      }));
      const readsBefore = mockStatus.mock.calls.length;
      await act(async () => {
        finishTurn({ disconnected: false });
        await flush();
      });
      await waitFor(() => expect(mockStatus.mock.calls.length).toBeGreaterThan(readsBefore));
      await waitFor(() => expect(listed(hook)).toEqual(['lost ack msg']));
      await waitFor(() => expect(hook.result.current.isLoading).toBe(true));

      const onAccepted2 = vi.fn();
      let retryResult = false;
      await act(async () => {
        retryResult = await hook.result.current.handleSendMessage('lost ack msg', null, null, {
          nextTurn: true,
          onAccepted: onAccepted2,
        });
      });
      expect(retryResult).toBe(true);
      expect(sentKeys[1]).toBe(sentKeys[0]);
      expect(onAccepted2).toHaveBeenCalledTimes(1);
      expect(listed(hook)).toEqual(['lost ack msg']);
      hook.unmount();
    });

    // DALTON-HOOK(chat-large-upload): refreshed queued messages display attachments, restore live upload refs on Edit, or warn when lost
    it('restores live upload refs on Edit after refresh and warns when an attachment cannot be restored', async () => {
      const liveAtt = {
        name: 'deck.pdf',
        type: 'pdf',
        mime_type: 'application/pdf',
        size: 2048,
        status: 'uploaded',
        upload_id: 'up-live-1',
      };
      const lostAtt = {
        name: 'expired.png',
        type: 'image',
        mime_type: 'image/png',
        size: 512,
        status: 'missing',
        missing: true,
      };
      const liveQueued = { content: '', request_key: 'rk-live', next_turn: true, attachments: [liveAtt] };
      const lostQueued = { content: 'old img', request_key: 'rk-lost', next_turn: true, attachments: [lostAtt] };
      const hook = await mount(threadStatus({
        can_reconnect: false,
        status: 'error',
        latest_turn_index: 1,
        pending_steers: [liveQueued, lostQueued],
      }));

      await waitFor(() => expect(hook.result.current.queuedTurns).toHaveLength(2));
      expect(hook.result.current.queuedTurns[0].carries).toEqual(['deck.pdf']);
      expect(hook.result.current.queuedTurns[1].carries).toEqual(['expired.png']);

      (takeBackSteer as Mock).mockResolvedValueOnce(liveQueued);
      await act(async () => { await hook.result.current.editQueued('rk-live'); });
      expect(hook.result.current.returnedDraft?.files).toEqual([
        expect.objectContaining({ uploadId: 'up-live-1', type: 'application/pdf' }),
      ]);
      expect(hook.result.current.returnedDraft?.files[0].file.name).toBe('deck.pdf');
      expect(messages(hook).some((m) => m.role === 'notification' && m.content === 'chatView:chat.queuedFilesNotReturned')).toBe(false);

      (takeBackSteer as Mock).mockResolvedValueOnce(lostQueued);
      await act(async () => { await hook.result.current.editQueued('rk-lost'); });
      expect(messages(hook).some((m) => m.role === 'notification' && m.content === 'chatView:chat.queuedFilesNotReturned')).toBe(true);
    });

    it('keeps attachment metadata on a file-only queued message sent into the running turn', async () => {
      const fileAtt = { name: 'report.pdf', type: 'pdf', mime_type: 'application/pdf', size: 1024, upload_id: 'up-now' };
      const fileQueued = { content: '', request_key: 'rk-now', next_turn: true, attachments: [fileAtt] };
      const hook = await mount(threadStatus({
        can_reconnect: false,
        status: 'error',
        latest_turn_index: 1,
        pending_steers: [fileQueued],
      }));
      await waitFor(() => expect(hook.result.current.queuedTurns).toHaveLength(1));
      (sendSteerNow as Mock).mockResolvedValueOnce(true);
      await act(async () => { await hook.result.current.sendQueuedNow('rk-now'); });
      expect(steerBubbles(hook).at(-1)).toMatchObject({
        content: '',
        requestKey: 'rk-now',
        attachments: [expect.objectContaining({ name: 'report.pdf', upload_id: 'up-now' })],
      });
    });
  });
});
