import { api } from '@/api/client';
import { isDaltonLocalAuth } from '@/config/daltonAuth';
import { authSessionCheck } from '@/lib/authResets';
import { authGeneration, bearerTokenOf, getAuthHeaders, refreshAccessToken } from '@/lib/authToken';
import { RUN_STREAM_BEAT_MS, watchStreamSilence } from '@/lib/streamSilence';
import {
  FRESH_EYES_API_PREFIX,
  type CreateFreshEyesRequest,
  type FreshEyesOptionsResponse,
  type FreshEyesProcessItem,
  type FreshEyesRecord,
  type FreshEyesRunEndPayload,
  type FreshEyesSource,
  type FreshEyesStatus,
} from './freshEyesListApi';

export {
  FRESH_EYES_API_PREFIX,
  listFreshEyes,
  type CreateFreshEyesRequest,
  type FreshEyesAttachmentKind,
  type FreshEyesAttachmentOption,
  type FreshEyesError,
  type FreshEyesErrorType,
  type FreshEyesOptionsResponse,
  type FreshEyesProcessItem,
  type FreshEyesRecord,
  type FreshEyesRunEndPayload,
  type FreshEyesSource,
  type FreshEyesStatus,
} from './freshEyesListApi';

const MAX_STREAM_RECONNECTS = 5;
const RECONNECT_DELAYS_MS = [500, 1000, 2000, 4000, 4000] as const;

export interface ParsedSseFrame {
  id: string | null;
  event: string;
  data: Record<string, unknown> | null;
}

export interface FreshEyesStreamOptions {
  lastEventId?: string | null;
  signal: AbortSignal;
  onFrame: (frame: ParsedSseFrame) => void;
  onRunEnd: (payload: FreshEyesRunEndPayload) => void;
  onReconnecting?: (reconnecting: boolean) => void;
  onEventId?: (eventId: string) => void;
}

export interface FreshEyesStreamResult {
  ended: boolean;
  aborted: boolean;
  exhausted?: boolean;
  forbiddenOrGone?: boolean;
  lastEventId: string | null;
}

export async function fetchFreshEyesOptions(
  parentThreadId: string,
  parentResponseId: string,
): Promise<FreshEyesOptionsResponse> {
  const { data } = await api.get<FreshEyesOptionsResponse>(`${FRESH_EYES_API_PREFIX}/options`, {
    params: {
      parent_thread_id: parentThreadId,
      parent_response_id: parentResponseId,
    },
  });
  return {
    question: data.question ?? '',
    turn_model: data.turn_model ?? null,
    attachments: Array.isArray(data.attachments) ? data.attachments : [],
    claude_code_available: Boolean(data.claude_code_available),
  };
}

/** A finished card waits on this read, so it gives up and settles from the stream instead. */
const READ_TIMEOUT_MS = 10_000;

export async function getFreshEyes(freshEyesId: string): Promise<FreshEyesRecord> {
  const { data } = await api.get<FreshEyesRecord>(
    `${FRESH_EYES_API_PREFIX}/${encodeURIComponent(freshEyesId)}`,
    { timeout: READ_TIMEOUT_MS },
  );
  return data;
}

export async function createFreshEyes(body: CreateFreshEyesRequest): Promise<FreshEyesRecord> {
  const { data } = await api.post<FreshEyesRecord>(FRESH_EYES_API_PREFIX, body);
  return data;
}

export async function stopFreshEyes(freshEyesId: string): Promise<FreshEyesRecord> {
  const { data } = await api.post<FreshEyesRecord>(
    `${FRESH_EYES_API_PREFIX}/${encodeURIComponent(freshEyesId)}/stop`,
  );
  return data;
}

export async function retryFreshEyes(freshEyesId: string): Promise<FreshEyesRecord> {
  const { data } = await api.post<FreshEyesRecord>(
    `${FRESH_EYES_API_PREFIX}/${encodeURIComponent(freshEyesId)}/retry`,
  );
  return data;
}

export function canRetryFreshEyes(status: FreshEyesStatus): boolean {
  return status === 'error' || status === 'interrupted' || status === 'cancelled';
}

/** Parse one raw SSE block (separated by blank line) into id / event / JSON data. */
export function parseSseBlock(block: string): ParsedSseFrame | null {
  let id: string | null = null;
  let event = 'message';
  const dataLines: string[] = [];

  for (const rawLine of block.split(/\r?\n/)) {
    if (!rawLine || rawLine.startsWith(':')) continue;
    const colon = rawLine.indexOf(':');
    const field = colon === -1 ? rawLine : rawLine.slice(0, colon);
    const value = colon === -1 ? '' : rawLine.slice(colon + 1).replace(/^ /, '');
    if (field === 'id') id = value.trim() || null;
    else if (field === 'event') event = value.trim() || 'message';
    else if (field === 'data') dataLines.push(value);
  }

  if (dataLines.length === 0 && id === null && event === 'message') return null;

  let data: Record<string, unknown> | null = null;
  if (dataLines.length > 0) {
    try {
      const parsed: unknown = JSON.parse(dataLines.join('\n'));
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        data = parsed as Record<string, unknown>;
      }
    } catch {
      data = null;
    }
  }
  return { id, event, data };
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

function isAbortError(err: unknown): boolean {
  return (err as { name?: string } | null)?.name === 'AbortError';
}

function makeHttpError(status: number): Error & { status: number } {
  const err = new Error(`Fresh eyes stream HTTP ${status}`) as Error & { status: number };
  err.status = status;
  return err;
}

/**
 * Consume `GET /api/v1/dalton/fresh-eyes/{id}/stream` with `Last-Event-ID`
 * resume and `watchStreamSilence` dead-socket detection.
 */
export async function openFreshEyesStream(
  freshEyesId: string,
  opts: FreshEyesStreamOptions,
): Promise<FreshEyesStreamResult> {
  const baseURL = api.defaults.baseURL ?? '';
  const url = `${baseURL}${FRESH_EYES_API_PREFIX}/${encodeURIComponent(freshEyesId)}/stream`;
  let lastEventId = opts.lastEventId ?? null;
  let attempts = 0;

  const noteEventId = (id: string) => {
    lastEventId = id;
    opts.onEventId?.(id);
  };

  while (!opts.signal.aborted) {
    const sameSession = authSessionCheck();
    const authHeaders = await getAuthHeaders();
    if (opts.signal.aborted) {
      return { ended: false, aborted: true, lastEventId };
    }
    const sentToken = bearerTokenOf(new Headers(authHeaders).get('Authorization'));
    const sentGen = sentToken ? authGeneration() : undefined;
    const headers: Record<string, string> = {
      ...authHeaders,
      Accept: 'text/event-stream',
      ...(lastEventId ? { 'Last-Event-ID': lastEventId } : {}),
    };

    const attemptController = new AbortController();
    let silentDrop = false;
    const onParentAbort = () => attemptController.abort();
    opts.signal.addEventListener('abort', onParentAbort, { once: true });
    const silence = watchStreamSilence(RUN_STREAM_BEAT_MS, () => {
      silentDrop = true;
      attemptController.abort();
    });

    const cleanupAttempt = () => {
      silence.stop();
      opts.signal.removeEventListener('abort', onParentAbort);
    };

    let res: Response;
    try {
      res = await fetch(url, { method: 'GET', headers, signal: attemptController.signal });
      if (isDaltonLocalAuth && res.status === 401) {
        const sameAccount = () => sameSession() && (sentGen === undefined || sentGen === authGeneration());
        if (sameAccount()) {
          const refreshed = await refreshAccessToken(sentToken);
          if (refreshed && sameAccount()) {
            res = await fetch(url, {
              method: 'GET',
              headers: { ...headers, Authorization: `Bearer ${refreshed}` },
              signal: attemptController.signal,
            });
          }
        }
      }
    } catch (err) {
      cleanupAttempt();
      if (opts.signal.aborted || (!silentDrop && isAbortError(err))) {
        return { ended: false, aborted: true, lastEventId };
      }
      if (attempts >= MAX_STREAM_RECONNECTS) {
        opts.onReconnecting?.(false);
        return { ended: false, aborted: false, exhausted: true, lastEventId };
      }
      opts.onReconnecting?.(true);
      const delay = RECONNECT_DELAYS_MS[Math.min(attempts, RECONNECT_DELAYS_MS.length - 1)];
      attempts += 1;
      await sleep(delay, opts.signal);
      continue;
    }

    if (!res.ok) {
      cleanupAttempt();
      if (res.status === 403 || res.status === 404) {
        opts.onReconnecting?.(false);
        return { ended: false, aborted: false, forbiddenOrGone: true, lastEventId };
      }
      if (res.status >= 400 && res.status < 500) {
        opts.onReconnecting?.(false);
        throw makeHttpError(res.status);
      }
      if (attempts >= MAX_STREAM_RECONNECTS) {
        opts.onReconnecting?.(false);
        return { ended: false, aborted: false, exhausted: true, lastEventId };
      }
      opts.onReconnecting?.(true);
      const delay = RECONNECT_DELAYS_MS[Math.min(attempts, RECONNECT_DELAYS_MS.length - 1)];
      attempts += 1;
      await sleep(delay, opts.signal);
      continue;
    }

    if (!res.body) {
      cleanupAttempt();
      opts.onReconnecting?.(false);
      return { ended: false, aborted: false, exhausted: true, lastEventId };
    }

    opts.onReconnecting?.(false);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let sawRunEnd = false;

    try {
      while (!attemptController.signal.aborted) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value && value.byteLength > 0) silence.heard();
        buffer += decoder.decode(value, { stream: true });
        let sep = buffer.search(/\r?\n\r?\n/);
        while (sep !== -1) {
          const rawBlock = buffer.slice(0, sep);
          const matchLen = buffer.slice(sep).startsWith('\r\n\r\n') ? 4 : 2;
          buffer = buffer.slice(sep + matchLen);
          const frame = parseSseBlock(rawBlock);
          if (frame) {
            if (frame.id) noteEventId(frame.id);
            if (frame.event === 'run_end' && frame.data) {
              attempts = 0;
              sawRunEnd = true;
              opts.onRunEnd(frame.data as unknown as FreshEyesRunEndPayload);
              break;
            }
            if (frame.data !== null) {
              attempts = 0;
            }
            opts.onFrame(frame);
          }
          sep = buffer.search(/\r?\n\r?\n/);
        }
        if (sawRunEnd) break;
      }
      if (!sawRunEnd && !silentDrop && buffer.trim()) {
        const tail = parseSseBlock(buffer);
        if (tail) {
          if (tail.id) noteEventId(tail.id);
          if (tail.event === 'run_end' && tail.data) {
            attempts = 0;
            sawRunEnd = true;
            opts.onRunEnd(tail.data as unknown as FreshEyesRunEndPayload);
          } else {
            if (tail.data !== null) {
              attempts = 0;
            }
            opts.onFrame(tail);
          }
        }
      }
    } catch (err) {
      if (opts.signal.aborted || (!silentDrop && isAbortError(err))) {
        return { ended: false, aborted: true, lastEventId };
      }
      if (attempts >= MAX_STREAM_RECONNECTS) {
        opts.onReconnecting?.(false);
        return { ended: false, aborted: false, exhausted: true, lastEventId };
      }
      opts.onReconnecting?.(true);
      const delay = RECONNECT_DELAYS_MS[Math.min(attempts, RECONNECT_DELAYS_MS.length - 1)];
      attempts += 1;
      await sleep(delay, opts.signal);
      continue;
    } finally {
      cleanupAttempt();
      try {
        await reader.cancel();
      } catch {
        // Ignore cancel errors on already-closed streams.
      }
    }

    if (sawRunEnd) {
      opts.onReconnecting?.(false);
      return { ended: true, aborted: false, lastEventId };
    }
    if (opts.signal.aborted) {
      return { ended: false, aborted: true, lastEventId };
    }
    if (attempts >= MAX_STREAM_RECONNECTS) {
      opts.onReconnecting?.(false);
      return { ended: false, aborted: false, exhausted: true, lastEventId };
    }
    opts.onReconnecting?.(true);
    const delay = RECONNECT_DELAYS_MS[Math.min(attempts, RECONNECT_DELAYS_MS.length - 1)];
    attempts += 1;
    await sleep(delay, opts.signal);
  }

  return { ended: false, aborted: true, lastEventId };
}

/**
 * Fold one live SSE frame (matching backend `stream.py`'s `AccumulatedOutput`)
 * into the card's incremental state.
 */
export interface FreshEyesLiveState {
  replyText: string;
  processItems: FreshEyesProcessItem[];
  sources: FreshEyesSource[];
}

export function applyFreshEyesFrame(
  prev: FreshEyesLiveState,
  frame: ParsedSseFrame,
): FreshEyesLiveState {
  const { event, data } = frame;
  if (!data || event === 'reasoning_signal') return prev;

  if (event === 'message_chunk') {
    const content = data.content;
    if (typeof content !== 'string' || !content) return prev;
    const contentType = data.content_type;
    if (contentType === 'reasoning') {
      const last = prev.processItems.at(-1);
      if (last && last.type === 'reasoning') {
        const nextItems = prev.processItems.slice(0, -1);
        nextItems.push({ ...last, content: (last.content ?? '') + content });
        return { ...prev, processItems: nextItems };
      }
      return {
        ...prev,
        processItems: [...prev.processItems, { type: 'reasoning', content }],
      };
    }
    if (contentType === 'text') {
      return { ...prev, replyText: prev.replyText + content };
    }
    return prev;
  }

  if (event === 'tool_calls') {
    const calls = Array.isArray(data.tool_calls) ? data.tool_calls : [];
    if (calls.length === 0) return prev;
    const nextItems = [...prev.processItems];
    for (const raw of calls) {
      if (!raw || typeof raw !== 'object') continue;
      const call = raw as Record<string, unknown>;
      const id = String(call.id ?? '');
      const item: FreshEyesProcessItem = {
        type: 'tool_call',
        id,
        name: String(call.name ?? ''),
        args: (call.args && typeof call.args === 'object' ? call.args : {}) as Record<string, unknown>,
        status: 'running',
      };
      const idx = id ? nextItems.findIndex((it) => it.type === 'tool_call' && it.id === id) : -1;
      if (idx >= 0) nextItems[idx] = item;
      else nextItems.push(item);
    }
    return { ...prev, processItems: nextItems };
  }

  if (event === 'tool_call_result') {
    const callId = String(data.tool_call_id ?? '');
    const status: 'done' | 'error' = data.status === 'error' ? 'error' : 'done';
    const rawContent = typeof data.content === 'string' ? data.content : '';
    const summary = rawContent.length > 1000 ? `${rawContent.slice(0, 1000)}...` : rawContent;
    const nextItems = [...prev.processItems];
    const idx = callId ? nextItems.findIndex((it) => it.type === 'tool_call' && it.id === callId) : -1;
    if (idx >= 0) {
      nextItems[idx] = { ...nextItems[idx], status, result_preview: summary };
    } else {
      nextItems.push({
        type: 'tool_call',
        id: callId,
        name: String(data.name ?? ''),
        status,
        result_preview: summary,
      });
    }
    return { ...prev, processItems: nextItems };
  }

  if (event === 'provenance') {
    return { ...prev, sources: [...prev.sources, { ...data }] };
  }

  return prev;
}
