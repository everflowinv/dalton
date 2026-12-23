import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import { parseSentMessage } from '@/components/ui/chat-input.wire';
import {
  applyFreshEyesFrame,
  openFreshEyesStream,
  parseSseBlock,
  type FreshEyesLiveState,
  type FreshEyesRunEndPayload,
  type ParsedSseFrame,
} from '../freshEyesApi';
import { buildFreshEyesCompareMessage, fullTurnReplyText } from '../freshEyesCompare';
import { FRESH_EYES_CONTAINER_ATTR, freshEyesSpeaker } from '../freshEyesQuote';

const h = vi.hoisted(() => ({
  getAuthHeaders: vi.fn(async () => ({ Authorization: 'Bearer test-token' })),
}));

vi.mock('@/lib/authToken', () => ({
  getAuthHeaders: () => h.getAuthHeaders(),
  bearerTokenOf: () => 'test-token',
  authGeneration: () => 1,
  refreshAccessToken: async () => null,
}));

vi.mock('@/lib/authResets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/authResets')>();
  return {
    ...actual,
    authSessionCheck: () => () => true,
  };
});

function makeSseResponse(chunks: string[]): Response {
  const enc = new TextEncoder();
  let idx = 0;
  const body = {
    getReader() {
      return {
        read: async () => {
          if (idx >= chunks.length) return { done: true as const, value: undefined };
          const value = enc.encode(chunks[idx++]);
          return { done: false as const, value };
        },
        cancel: async () => {},
      };
    },
  };
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'Content-Type': 'text/event-stream' }),
    body,
  } as unknown as Response;
}

describe('parseSseBlock', () => {
  it('parses id, event, and multi-line JSON data with CRLF', () => {
    const frame = parseSseBlock('id: 12\r\nevent: message_chunk\r\ndata: {"content_type":"text",\r\ndata: "content":"hi"}');
    expect(frame).toEqual({
      id: '12',
      event: 'message_chunk',
      data: { content_type: 'text', content: 'hi' },
    });
  });

  it('ignores comment keepalives', () => {
    expect(parseSseBlock(': keep-alive')).toBeNull();
  });
});

describe('applyFreshEyesFrame', () => {
  it('folds text, reasoning, tool_calls, tool_call_result, and provenance frames', () => {
    let state: FreshEyesLiveState = { replyText: '', processItems: [], sources: [] };
    state = applyFreshEyesFrame(state, {
      id: '1',
      event: 'message_chunk',
      data: { content_type: 'reasoning', content: 'Step 1 ' },
    });
    state = applyFreshEyesFrame(state, {
      id: '2',
      event: 'message_chunk',
      data: { content_type: 'reasoning', content: 'done.' },
    });
    state = applyFreshEyesFrame(state, {
      id: '3',
      event: 'tool_calls',
      data: { tool_calls: [{ id: 'tc-1', name: 'web_search', args: { query: 'NVDA' } }] },
    });
    state = applyFreshEyesFrame(state, {
      id: '4',
      event: 'tool_call_result',
      data: { tool_call_id: 'tc-1', name: 'web_search', status: 'ok', content: 'Found 3 hits' },
    });
    state = applyFreshEyesFrame(state, {
      id: '5',
      event: 'message_chunk',
      data: { content_type: 'text', content: 'Revenue rose ' },
    });
    state = applyFreshEyesFrame(state, {
      id: '6',
      event: 'message_chunk',
      data: { content_type: 'text', content: '20%.' },
    });
    state = applyFreshEyesFrame(state, {
      id: '7',
      event: 'provenance',
      data: { title: 'IR release', url: 'https://example.com/ir' },
    });

    expect(state.replyText).toBe('Revenue rose 20%.');
    expect(state.processItems).toEqual([
      { type: 'reasoning', content: 'Step 1 done.' },
      { type: 'tool_call', id: 'tc-1', name: 'web_search', args: { query: 'NVDA' }, status: 'done', result_preview: 'Found 3 hits' },
    ]);
    expect(state.sources).toEqual([{ title: 'IR release', url: 'https://example.com/ir' }]);
  });
});

describe('openFreshEyesStream', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    h.getAuthHeaders.mockReset().mockImplementation(async () => ({ Authorization: 'Bearer test-token' }));
  });

  it('does not call fetch when aborted while awaiting auth headers', async () => {
    let resolveAuth!: (headers: { Authorization: string }) => void;
    h.getAuthHeaders.mockImplementationOnce(
      () => new Promise<{ Authorization: string }>((resolve) => { resolveAuth = resolve; }),
    );
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();
    const promise = openFreshEyesStream('fe-abort', {
      signal: controller.signal,
      onFrame: () => {},
      onRunEnd: () => {},
    });

    controller.abort();
    resolveAuth({ Authorization: 'Bearer late' });
    const res = await promise;

    expect(fetchMock).not.toHaveBeenCalled();
    expect(res).toEqual({ ended: false, aborted: true, lastEventId: null });
  });

  it('reconnects with Last-Event-ID after a mid-stream drop and ends on run_end', async () => {
    const calls: Array<{ url: string; lastEventId: string | null }> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({ url: String(input), lastEventId: headers.get('Last-Event-ID') });
      if (calls.length === 1) {
        return makeSseResponse([
          'id: 7\nevent: message_chunk\ndata: {"content_type":"text","content":"Part 1"}\n\n',
        ]);
      }
      return makeSseResponse([
        'id: 8\nevent: message_chunk\ndata: {"content_type":"text","content":" Part 2"}\n\n',
        'event: run_end\ndata: {"fresh_eyes_id":"fe-1","attempt_id":"att-1","status":"completed","error":null}\n\n',
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const frames: ParsedSseFrame[] = [];
    const ends: FreshEyesRunEndPayload[] = [];
    const reconnects: boolean[] = [];
    const controller = new AbortController();

    const promise = openFreshEyesStream('fe-1', {
      signal: controller.signal,
      onFrame: (f) => frames.push(f),
      onRunEnd: (p) => ends.push(p),
      onReconnecting: (v) => reconnects.push(v),
    });

    await vi.runAllTimersAsync();
    const result = await promise;

    expect(calls).toHaveLength(2);
    expect(calls[0].lastEventId).toBeNull();
    expect(calls[1].lastEventId).toBe('7');
    expect(frames.map((f) => f.id)).toEqual(['7', '8']);
    expect(ends).toEqual([
      { fresh_eyes_id: 'fe-1', attempt_id: 'att-1', status: 'completed', error: null },
    ]);
    expect(reconnects).toContain(true);
    expect(reconnects.at(-1)).toBe(false);
    expect(result).toEqual({ ended: true, aborted: false, lastEventId: '8' });
  });

  it('returns forbiddenOrGone immediately on 403 and 404 without retrying', async () => {
    for (const status of [403, 404]) {
      const fetchMock = vi.fn(async () => new Response('Denied', { status }));
      vi.stubGlobal('fetch', fetchMock);
      const controller = new AbortController();
      const res = await openFreshEyesStream('fe-denied', {
        signal: controller.signal,
        onFrame: () => {},
        onRunEnd: () => {},
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(res).toEqual({ ended: false, aborted: false, forbiddenOrGone: true, lastEventId: null });
    }
  });

  it('stops reconnecting when the server repeatedly closes the stream with no frames', async () => {
    const fetchMock = vi.fn(async () => makeSseResponse([]));
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();
    const promise = openFreshEyesStream('fe-empty', {
      signal: controller.signal,
      onFrame: () => {},
      onRunEnd: () => {},
    });
    await vi.runAllTimersAsync();
    const res = await promise;
    expect(fetchMock).toHaveBeenCalledTimes(6);
    expect(res).toEqual({ ended: false, aborted: false, exhausted: true, lastEventId: null });
  });
});

describe('buildFreshEyesCompareMessage & fullTurnReplyText', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  it('concatenates multiple assistant bubbles in the same turn in order', () => {
    const text = fullTurnReplyText(
      [
        { turnIndex: 0, message: { role: 'user', content: 'hi' } },
        { turnIndex: 0, message: { role: 'assistant', content: 'Part A' } },
        { turnIndex: 0, message: { role: 'user', content: 'steer note' } },
        { turnIndex: 0, message: { role: 'assistant', content: 'Part B' } },
        { turnIndex: 1, message: { role: 'assistant', content: 'Other turn' } },
      ],
      0,
    );
    expect(text).toBe('Part A\n\nPart B');
  });

  it('includes both untruncated answers as quote blocks with zh-CN copy', () => {
    const longMain = `Main-${'A'.repeat(2500)}`;
    const longIndep = `Indep-${'B'.repeat(2500)}`;
    const msg = buildFreshEyesCompareMessage({ mainText: longMain, independentText: longIndep, t: i18n.t });

    expect(msg).toContain('<quote source="主回答">');
    expect(msg).toContain('<quote source="独立回答">');
    expect(msg).toContain(longMain);
    expect(msg).toContain(longIndep);
    expect(msg).toContain(
      '请对照上面两份回答，列出：① 分歧，以及各自依据的事实或假设；② 只有一方提到的观点，注明是哪一方；③ 两份回答共同支持的判断。引用独立回答时保持原文。',
    );
    const parts = parseSentMessage(msg);
    expect(parts.filter((p) => p.kind === 'context')).toHaveLength(2);
  });

  it('renders English copy with no Chinese characters', async () => {
    await i18n.changeLanguage('en-US');
    const msg = buildFreshEyesCompareMessage({
      mainText: 'Main conclusion.',
      independentText: 'Independent view.',
      t: i18n.t,
    });
    expect(msg).not.toMatch(/[\u4e00-\u9fff]/);
    expect(msg).toContain(
      'Please compare the two answers above and list: (1) divergences and the facts or assumptions each relies on; (2) points raised by only one side, noting which side; (3) conclusions supported by both answers. Keep quotes of the independent answer verbatim.',
    );
  });
});

describe('freshEyesSpeaker', () => {
  it('returns localized source label only when range stays wholly inside a card', async () => {
    await i18n.changeLanguage('zh-CN');
    const card = document.createElement('div');
    card.setAttribute(FRESH_EYES_CONTAINER_ATTR, 'fe-1');
    const inside = document.createElement('p');
    inside.textContent = 'Independent text';
    card.appendChild(inside);
    const outside = document.createElement('p');
    outside.textContent = 'Main reply text';
    document.body.append(card, outside);

    const insideRange = document.createRange();
    insideRange.selectNodeContents(inside);
    expect(freshEyesSpeaker({ kind: 'selection', id: 1, text: 'Independent text', range: insideRange, backward: false }, i18n.t)).toBe('独立回答');

    const outsideRange = document.createRange();
    outsideRange.selectNodeContents(outside);
    expect(freshEyesSpeaker({ kind: 'selection', id: 2, text: 'Main reply text', range: outsideRange, backward: false }, i18n.t)).toBeNull();

    const crossingRange = document.createRange();
    crossingRange.setStart(inside.firstChild!, 0);
    crossingRange.setEnd(outside.firstChild!, 4);
    expect(freshEyesSpeaker({ kind: 'selection', id: 3, text: 'mix', range: crossingRange, backward: false }, i18n.t)).toBeNull();

    card.remove();
    outside.remove();
  });
});
