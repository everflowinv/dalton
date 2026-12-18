/**
 * Synthetic, deterministic chat data for the measurement spec.
 *
 * Shapes follow what the client parses, not a guess at the server:
 *  - replay events: web/src/pages/ChatAgent/session/history/replayHistory.ts
 *    (history_page / user_message / message_chunk / tool_calls /
 *    tool_call_result / replay_done, every turn event carrying `turn_index`)
 *    and the backend generator src/server/app/threads/messaging.py
 *    (history_page first, replay_done last, ids numbered from 1).
 *  - per-event fields: web/e2e/helpers/mockResponses.js `sseEvents` (validated
 *    there against production captures) and web/e2e/fixtures/*.json (real
 *    captures: WebSearch / ExecuteCode tool calls).
 *  - live send stream: web/e2e/perf/streamFixture.js `buildEvents`.
 *
 * Each turn's message_chunk `id` is unique on purpose: a DALTON-HOOK
 * (deliverable-text, replayHistory.ts) keeps the server's message id as the
 * bubble id, so a shared id would collapse bubbles into one React key.
 */

export const WS = 'a0000001-0000-4000-8000-000000000001';
export const TH = 'b0000001-0000-4000-8000-000000000001';
export const END_MARKER = 'END-OF-PERF-REPLY';

export interface SseEvent {
  event: string;
  data: Record<string, unknown>;
  /** Pause after this event, ms (live stream only). */
  delayAfter?: number;
}

// --- markdown building blocks -------------------------------------------

const PARAS = [
  'Revenue growth **accelerated to 18% year over year**, driven by the data-center segment, while gross margin expanded 140 bps on mix. Management guided *above* consensus and reiterated the capex envelope.',
  'The balance sheet remains net cash positive at `$4.2B`, and free cash flow conversion improved to 92% of adjusted EBITDA. See the [10-Q filing](https://example.com/10q) for segment detail.',
  'Risks include customer concentration (top three customers are 41% of revenue), export-control exposure in two regions, and a lumpy services backlog that can move quarterly recognition by several points.',
  'Valuation sits at 24x forward earnings against a five-year median of 19x; the premium is roughly explained by the growth differential, but it leaves little room for a guidance miss.',
  '营收同比增长 **18%**，数据中心业务贡献主要增量；毛利率因产品结构改善提升 140 个基点。管理层对下季度的指引高于市场一致预期。',
];

const TICKERS = ['NVDA', 'AAPL', 'MSFT', 'AMZN', 'TSLA', 'META', 'GOOGL', 'AMD', 'TSM', 'AVGO'];

function para(i: number): string {
  return PARAS[i % PARAS.length];
}

function list(i: number): string {
  return [
    `- **Thesis ${i}.1**: the installed base compounds services revenue at ~30% with minimal incremental capex.`,
    `- **Thesis ${i}.2**: pricing power holds while the competitor roadmap slips by two quarters.`,
    `  - Sub-point: channel checks in ${['Taiwan', 'Korea', 'Germany', 'Texas'][i % 4]} corroborate lead times.`,
    `- **Thesis ${i}.3**: buybacks absorb dilution; the share count is flat since 2023.`,
  ].join('\n');
}

export function pythonBlock(i: number, lines = 30): string {
  const body = ['import pandas as pd', 'import numpy as np', ''];
  for (let k = 0; body.length < lines; k++) {
    body.push(
      `def signal_${i}_${k}(prices: pd.DataFrame, window: int = ${10 + ((i + k) % 20)}) -> pd.Series:`,
      `    close = prices["close"].astype(float)`,
      `    z = (close - close.rolling(window).mean()) / close.rolling(window).std(ddof=0)`,
      `    return z.clip(-3, 3).fillna(0.0)  # ${TICKERS[(i + k) % TICKERS.length]}`,
      '',
    );
  }
  return '```python\n' + body.slice(0, lines).join('\n') + '\n```';
}

function jsonBlock(i: number): string {
  const obj = {
    symbol: TICKERS[i % TICKERS.length],
    quarter: `Q${(i % 4) + 1} FY27`,
    revenue_bn: 30 + (i % 17),
    segments: [{ name: 'Data Center', share: 0.88 }, { name: 'Gaming', share: 0.08 }],
  };
  return '```json\n' + JSON.stringify(obj, null, 2) + '\n```';
}

/** A GFM table of `rows` body rows and `cols` columns, deterministic. */
export function markdownTable(rows: number, cols = 8, seed = 0): string {
  const head = ['Ticker', ...Array.from({ length: cols - 1 }, (_, c) => `FY${2018 + c} ($M)`)];
  const out = [`| ${head.join(' | ')} |`, `|${head.map((_, c) => (c === 0 ? '---' : '---:')).join('|')}|`];
  for (let r = 0; r < rows; r++) {
    const cells = [`${TICKERS[(r + seed) % TICKERS.length]}-${r + 1}`];
    for (let c = 1; c < cols; c++) cells.push((((r + 1) * 7919 + c * 104729 + seed * 13) % 100000 / 10).toFixed(1));
    out.push(`| ${cells.join(' | ')} |`);
  }
  return out.join('\n');
}

/**
 * One assistant reply. Mixed on purpose: every reply has prose and a list,
 * every 3rd a 30-line Python fence, every 4th a 12-row table, every 10th a JSON
 * fence. `tableRows` > 0 adds a large table to every reply instead (the
 * tables scenario).
 */
export function replyMarkdown(i: number, { tableRows = 0 }: { tableRows?: number } = {}): string {
  const parts = [`## ${TICKERS[i % TICKERS.length]} check-in #${i + 1}`, para(i), list(i), para(i + 1)];
  if (tableRows > 0) parts.push(markdownTable(tableRows, 8, i));
  else if (i % 4 === 0) parts.push(markdownTable(12, 6, i));
  if (i % 3 === 0) parts.push(pythonBlock(i));
  if (i % 10 === 0) parts.push(jsonBlock(i));
  parts.push(`Bottom line for turn ${i + 1}: constructive into the print.`);
  return parts.join('\n\n');
}

// --- replay (history) ----------------------------------------------------

function iso(base: number, minutes: number): string {
  return new Date(base + minutes * 60_000).toISOString();
}
const T0 = Date.UTC(2026, 10, 1, 9, 0, 0);

/** Every replay event of one settled turn, in the order the server writes them. */
export function turnEvents(t: number, opts: { tableRows?: number; toolCalls?: number } = {}): SseEvent[] {
  const runId = `run-perf-${t}`;
  const msgId = `lc_run--perf-${t}`;
  const base = { thread_id: TH, turn_index: t, response_id: `resp-${t}` };
  const assistant = { ...base, agent: 'model:perf', id: msgId, role: 'assistant' };
  const toolCount = opts.toolCalls ?? (t % 3) + 1;
  const events: SseEvent[] = [
    {
      event: 'user_message',
      data: {
        ...base,
        content: `Turn ${t + 1}: update me on ${TICKERS[t % TICKERS.length]} — margins, cash and what changed since last week?`,
        timestamp: iso(T0, t * 7),
        run_id: runId,
        run_completed_at: iso(T0, t * 7 + 3),
        metadata: { msg_type: 'agent', workspace_id: WS },
      },
    },
    { event: 'message_chunk', data: { ...assistant, content: 'start', content_type: 'reasoning_signal' } },
    { event: 'message_chunk', data: { ...assistant, content: `Plan: pull filings for ${TICKERS[t % TICKERS.length]}, compute margins, compare with last week.`, content_type: 'reasoning' } },
    { event: 'message_chunk', data: { ...assistant, content: 'complete', content_type: 'reasoning_signal' } },
  ];
  const calls = Array.from({ length: toolCount }, (_, k) => ({
    id: `call_perf_${t}_${k}`,
    name: k % 2 === 0 ? 'WebSearch' : 'ExecuteCode',
    args: k % 2 === 0
      ? { query: `${TICKERS[(t + k) % TICKERS.length]} earnings guidance ${2026 - (k % 3)}`, time_range: 'm' }
      : { code: `import pandas as pd\ndf = pd.read_parquet("data/${TICKERS[(t + k) % TICKERS.length]}.parquet")\nprint(df.tail())` },
    type: 'tool_call',
  }));
  events.push({ event: 'tool_calls', data: { ...assistant, tool_calls: calls, finish_reason: 'tool_calls' } });
  for (const call of calls) {
    events.push({
      event: 'tool_call_result',
      data: {
        ...base,
        agent: 'tools',
        id: `result-${call.id}`,
        role: 'assistant',
        tool_call_id: call.id,
        content: call.name === 'WebSearch'
          ? JSON.stringify([{ type: 'page', title: `${call.args.query} — coverage`, url: `https://example.com/${t}/${call.id}`, content: para(t), position: 1 }])
          : '         close      ma\n2026-11-28  181.2  176.4\n2026-12-01  183.9  177.0',
        content_type: 'text',
      },
    });
  }
  events.push({ event: 'message_chunk', data: { ...assistant, content: replyMarkdown(t, opts), content_type: 'text' } });
  events.push({ event: 'message_chunk', data: { ...assistant, content: '', content_type: 'text', finish_reason: 'stop' } });
  return events;
}

/**
 * The body of GET /threads/{id}/messages/replay for a thread of `turns`
 * settled turns. With `paged` the request's `limit` / `before_turn` are
 * honoured the way the server does (newest turns first, a `history_page`
 * header); without it every turn comes back, as from a server that predates
 * paging (the client then treats the whole thread as loaded).
 */
export function replayBody(url: URL, turns: number, opts: { paged: boolean; tableRows?: number }): string {
  const limit = Number(url.searchParams.get('limit') || 0);
  const before = url.searchParams.get('before_turn');
  const paging = opts.paged && (limit > 0 || before !== null);
  let end = before !== null ? Math.min(Number(before), turns) : turns;
  if (!opts.paged) end = turns;
  const start = paging ? Math.max(0, end - (limit || 20)) : 0;
  const events: SseEvent[] = [];
  if (paging) events.push({ event: 'history_page', data: { first_turn_index: start, has_more: start > 0 } });
  for (let t = start; t < end; t++) events.push(...turnEvents(t, opts));
  events.push({ event: 'replay_done', data: before === null ? { thread_id: TH, latest_run_id: turns ? `run-perf-${turns - 1}` : null } : { thread_id: TH } });
  return toSse(events);
}

export function toSse(events: SseEvent[]): string {
  return events.map((ev, i) => `id: ${i + 1}\nevent: ${ev.event}\ndata: ${JSON.stringify(ev.data)}\n\n`).join('');
}

// --- live send stream ------------------------------------------------------

/** Split into token-sized pieces (about `size` chars, never inside a surrogate pair). */
export function chunk(text: string, size: number): string[] {
  const out: string[] = [];
  for (let i = 0; i < text.length;) {
    let end = Math.min(text.length, i + size);
    if (end < text.length && /[\uD800-\uDBFF]/.test(text[end - 1])) end += 1;
    out.push(text.slice(i, end));
    i = end;
  }
  return out;
}

/** The streamed reply: ~`tokens` tokens of mixed markdown (≈4 chars/token), or one big table. */
export function streamReply(tokens: number, { tableRows = 0 }: { tableRows?: number } = {}): string {
  if (tableRows > 0) {
    return ['Here is the full screen result:', markdownTable(tableRows, 8, 7), `That is every row. ${END_MARKER}`].join('\n\n');
  }
  const parts: string[] = ['# Deep dive'];
  for (let i = 0; parts.join('\n\n').length < tokens * 4; i++) {
    parts.push(`## Section ${i + 1}`, para(i), list(i), para(i + 2));
    if (i % 2 === 0) parts.push(pythonBlock(i, 14));
    if (i % 3 === 1) parts.push(markdownTable(10, 6, i));
  }
  parts.push(`Summary: constructive into the print. ${END_MARKER}`);
  return parts.join('\n\n');
}

/**
 * The POST /threads/{id}/messages stream for turn `turnIndex`: reasoning, two
 * tool calls with results, then the reply in `chunkChars` pieces. Mirrors
 * e2e/perf/streamFixture.js buildEvents, with the turn index of a thread that
 * already holds `turnIndex` turns.
 */
export function streamEvents(turnIndex: number, reply: string, chunkChars: number): SseEvent[] {
  const msgId = `lc_run--perf-live-${turnIndex}`;
  const base = { thread_id: TH, turn_index: turnIndex };
  const assistant = { ...base, agent: 'model:perf', id: msgId, role: 'assistant' };
  const events: SseEvent[] = [
    { event: 'message_chunk', data: { ...assistant, content: 'start', content_type: 'reasoning_signal' } },
    ...chunk('Framing: growth, margins, cash, risks, valuation; pull eight quarters first, then write.', chunkChars)
      .map((c) => ({ event: 'message_chunk', data: { ...assistant, content: c, content_type: 'reasoning' } })),
    { event: 'message_chunk', data: { ...assistant, content: 'complete', content_type: 'reasoning_signal' } },
  ];
  const calls = ['call_live_1', 'call_live_2'].map((id, k) => ({ id, name: 'WebSearch', args: { query: `perf query ${k}` }, type: 'tool_call' }));
  events.push({ event: 'tool_calls', data: { ...assistant, tool_calls: calls, finish_reason: 'tool_calls' } });
  events.push({ event: 'message_chunk', data: { ...assistant, content: '', content_type: 'text', finish_reason: 'tool_calls' } });
  for (const call of calls) {
    events.push({ event: 'tool_call_result', data: { ...base, agent: 'tools', id: `result-${call.id}`, role: 'assistant', tool_call_id: call.id, content: 'ok', content_type: 'text' }, delayAfter: 150 });
  }
  for (const c of chunk(reply, chunkChars)) events.push({ event: 'message_chunk', data: { ...assistant, content: c, content_type: 'text' } });
  events.push({ event: 'message_chunk', data: { ...assistant, content: '', content_type: 'text', finish_reason: 'stop' } });
  events.push({
    event: 'credit_usage',
    data: { thread_id: TH, tokens: { input_tokens: 10000, output_tokens: 2000, total_tokens: 12000 }, total_credits: 1.5, timestamp: new Date().toISOString() },
  });
  return events;
}
