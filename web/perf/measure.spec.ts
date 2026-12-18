/**
 * Front-end responsiveness measurements for four scenarios: a long chat, large
 * tables, the Excel preview, and a streaming reply. Nothing here talks to a
 * real backend: REST calls and the history replay are answered by Playwright
 * route interception in the browser; the one response that must arrive over
 * time (the send's SSE stream) comes from a small HTTP server this spec
 * starts on the API origin, 127.0.0.1:PERF_API_PORT.
 *
 * Run it with web/perf/playwright.config.ts (see web/perf/README.md). It is
 * not picked up by the default e2e suite (testDir ./e2e) or by Vitest.
 *
 * Mock sources (what each answer is modelled on):
 *  - REST defaults: web/e2e/helpers/mockResponses.js `defaultResponses`
 *    (imported, the e2e suite keeps it current) and the chat overrides in
 *    web/e2e/helpers/chatScenario.js `chatViewOverrides`.
 *  - History replay: GET /api/v1/threads/{id}/messages/replay, built by
 *    perf/fixtures/conversation.ts (see its header for sources).
 *  - Send stream: POST /api/v1/threads/{id}/messages, consumed by
 *    web/src/pages/ChatAgent/utils/api/transport.ts (fetch + ReadableStream).
 *  - File panel: GET /workspaces/{ws}/files (listing) and
 *    GET /workspaces/{ws}/files/download?path= (bytes, responseType
 *    arraybuffer: web/src/pages/ChatAgent/utils/api/files.ts).
 */
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { execSync } from 'node:child_process';
import { test, expect, type Page, type CDPSession, type Route } from '@playwright/test';
// Pure data; importing it starts nothing.
import { defaultResponses } from '../e2e/helpers/mockResponses.js';
import { WS, TH, END_MARKER, replayBody, streamEvents, streamReply, type SseEvent } from './fixtures/conversation';
import { buildWorkbook } from './fixtures/workbook';
import { installProbe } from './probe';

const API_PORT = Number(process.env.PERF_API_PORT || 4290);
const CPU_RATE = Number(process.env.PERF_CPU || 4);
const LONG_TURNS = Number(process.env.PERF_TURNS || 200); // 200 turns = 400 messages
const STREAM_TOKENS = Number(process.env.PERF_STREAM_TOKENS || 2000);
const CHUNK_CHARS = Number(process.env.PERF_CHUNK_CHARS || 4); // ≈ one token per event
const CHUNK_MS = Number(process.env.PERF_CHUNK_MS || 10);
const XLSX_ROWS = Number(process.env.PERF_XLSX_ROWS || 2000);
const XLSX_COLS = Number(process.env.PERF_XLSX_COLS || 20);
const TURN_DISPLAY = process.env.PERF_TURN_DISPLAY || ''; // '' = account default ('lean'); 'verbose' unfolds every turn's work
const VALID_SCENARIOS = new Set(['chat', 'tables', 'xlsx', 'stream']);
const ONLY = (process.env.PERF_ONLY || '').split(',').map((s) => s.trim()).filter(Boolean);
for (const name of ONLY) {
  if (!VALID_SCENARIOS.has(name)) {
    throw new Error(`Unknown PERF_ONLY scenario "${name}" (valid: ${[...VALID_SCENARIOS].join(', ')})`);
  }
}

const LABEL = process.env.PERF_LABEL || (() => {
  try { return execSync('git rev-parse --short HEAD').toString().trim(); } catch { return 'unlabeled'; }
})();

// ---------------------------------------------------------------------------
// The streaming half of the mock: one HTTP server on the API origin. Requests
// reach it only when the route handler below lets them through (the send).

interface LiveStream { events: SseEvent[]; delay: number }
let liveStream: LiveStream = { events: [], delay: CHUNK_MS };

function cors(origin: string | undefined, reqHeaders?: string): Record<string, string> {
  // Echo the origin: owner replays may go out with credentials (DALTON-HOOK
  // share-redaction in transport.ts), and `*` is refused with credentials.
  return {
    'Access-Control-Allow-Origin': origin || '*',
    'Access-Control-Allow-Credentials': 'true',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': reqHeaders || 'Content-Type, Authorization, Accept, X-Request-Key, Last-Event-ID',
    'Access-Control-Expose-Headers': 'Content-Location, X-Replay-Source, X-Dalton-Catalog-Revision',
  };
}

let server: http.Server | null = null;
test.beforeAll(async () => {
  server = http.createServer(async (req, res) => {
    const reqHeaders = typeof req.headers['access-control-request-headers'] === 'string'
      ? req.headers['access-control-request-headers']
      : undefined;
    const headers = cors(req.headers.origin, reqHeaders);
    if (req.method === 'OPTIONS') { res.writeHead(204, headers); res.end(); return; }
    const p = (req.url || '').split('?')[0];
    if (req.method === 'POST' && p === `/api/v1/threads/${TH}/messages`) {
      req.resume();
      res.writeHead(200, { ...headers, 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', Connection: 'keep-alive' });
      const { events, delay } = liveStream;
      for (let i = 0; i < events.length; i++) {
        if (res.destroyed) return;
        const ev = events[i];
        res.write(`id: ${i + 1}\nevent: ${ev.event}\ndata: ${JSON.stringify(ev.data)}\n\n`);
        const wait = ev.delayAfter ?? delay;
        if (wait > 0 && i < events.length - 1) await new Promise((r) => setTimeout(r, wait));
      }
      res.end();
      return;
    }
    res.writeHead(404, { ...headers, 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ detail: `perf mock server: no stream for ${req.method} ${p}` }));
  });
  await new Promise<void>((resolve, reject) => {
    server!.once('error', reject);
    server!.listen(API_PORT, '127.0.0.1', () => resolve());
  });
});
test.afterAll(async () => {
  if (!server) return;
  server.closeAllConnections();
  await new Promise((r) => server!.close(() => r(null)));
});

// ---------------------------------------------------------------------------
// The REST half: page.route in the browser.

interface Scenario {
  turns: number;
  /** Honour limit/before_turn like the server (newest page first, older on scroll). */
  paged?: boolean;
  /** Each reply carries a table of this many rows (tables scenario). */
  tableRows?: number;
  /** Workspace files: path -> bytes. */
  files?: Record<string, Buffer>;
}

type Handler = unknown | ((route: Route) => unknown);

function preferences(): Record<string, unknown> {
  const prefs = defaultResponses['GET /users/me/preferences'] as Record<string, any>;
  return {
    ...prefs,
    other_preference: {
      ...prefs.other_preference,
      reply_scroll: 'follow',
      ...(TURN_DISPLAY ? { turn_display: TURN_DISPLAY } : {}),
    },
  };
}

function restTable(s: Scenario): Record<string, Handler> {
  const workspace = {
    workspace_id: WS, name: 'Research', description: 'Main workspace', status: 'ready', is_home: false, config: {},
    created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z',
  };
  const thread = { thread_id: TH, workspace_id: WS, title: 'Perf conversation', created_at: '2025-01-01T00:00:00Z' };
  return {
    ...(defaultResponses as Record<string, Handler>),
    'GET /dalton/public-config': {
      auth_mode: 'oss',
      profile: 'core',
      brand_name: 'Dalton',
      brand_mark: 'langalpha',
      bot_name: '',
      default_user_locale: 'en-US',
      onboarding_auto_start: false,
      curated_empty_means_no_models: false,
      auth_user_id: 'local-dev-user',
    },
    'GET /dalton/capabilities': {
      profile: 'core',
      capabilities: [],
      brand_name: 'Dalton',
      ticker_logos: false,
    },
    'GET /dalton/credentials/status': {
      sharing: 'off',
      enabled: false,
      holder_user_id: null,
      credential_user_id: 'local-dev-user',
      is_pm: true,
      can_disconnect: true,
      can_invite: false,
      caller_tier: 'admin',
      colleague_sharing_enabled: false,
      auth_mode: 'oss',
    },
    'GET /dalton/coverage/units': { units: [], unclassified: [] },
    'GET /dalton/report-profiles': { profiles: [], radar_skills: [] },
    'GET /users/me/onboarding': {
      models: null,
      runs_on: null,
      plan_step_done_at: null,
      account_setup_completed_at: null,
      this_mac: null,
      setup_on: null,
      setup_step: null,
      setup_completed_at: '2025-01-01T00:00:00Z',
      created_at: '2025-01-01T00:00:00Z',
      updated_at: '2025-01-01T00:00:00Z',
    },
    'GET /users/me/preferences': preferences(),
    'GET /computers': { computers: [] },
    'GET /cli/approvals': { approvals: [] },
    'GET /vendor-terms/pending': { pending: [] },
    'GET /workspaces': { workspaces: [workspace], total: 1, limit: 20, offset: 0 },
    [`GET /workspaces/${WS}`]: workspace,
    [`POST /workspaces/${WS}/start`]: { workspace_id: WS, status: 'ready' },
    'GET /threads': { threads: [thread], total: 1 },
    [`GET /threads/${TH}`]: thread,
    [`GET /threads/${TH}/status`]: { can_reconnect: false, status: 'idle' },
    [`GET /threads/${TH}/feedback`]: [],
    [`POST /threads/${TH}/seen`]: { last_seen_run_seq: s.turns, latest_run_seq: s.turns },
    [`GET /threads/${TH}/turns`]: {
      thread_id: TH,
      turns: Array.from({ length: s.turns }, (_, i) => ({ turn_index: i, edit_checkpoint_id: `cp-edit-${i}`, regenerate_checkpoint_id: `cp-regen-${i}` })),
      retry_checkpoint_id: 'cp-retry',
    },
    [`GET /workspaces/${WS}/files`]: { files: Object.keys(s.files ?? {}) },
  };
}

const unmocked = new Map<string, number>();

async function installMocks(page: Page, s: Scenario): Promise<{ bytesServedAt: Map<string, number> }> {
  const table = restTable(s);
  const patterns = Object.entries(table).map(([key, value]) => {
    const [method, p] = key.split(' ', 2);
    const re = new RegExp(`^${p.replace(/[.+?^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '[^/]+')}$`);
    return { method, re, value, exact: !p.includes('*') };
  }).sort((a, b) => Number(b.exact) - Number(a.exact)); // exact paths before wildcards
  const bytesServedAt = new Map<string, number>();
  await page.route(new RegExp(`^http://(?:127\\.0\\.0\\.1|localhost):${API_PORT}/`), async (route) => {
    const req = route.request();
    const headers = cors(
      await req.headerValue('origin') ?? undefined,
      await req.headerValue('access-control-request-headers') ?? undefined,
    );
    const method = req.method();
    if (method === 'OPTIONS') return route.fulfill({ status: 204, headers });
    const url = new URL(req.url());
    const p = url.pathname.replace(/^\/api\/v1/, '');
    if (method === 'POST' && p === `/threads/${TH}/messages`) return route.continue(); // the streaming server
    if (method === 'GET' && p === `/threads/${TH}/messages/replay`) {
      return route.fulfill({ status: 200, headers: { ...headers, 'Content-Type': 'text/event-stream', 'X-Replay-Source': 'live' }, body: replayBody(url, s.turns, { paged: !!s.paged, tableRows: s.tableRows }) });
    }
    if (method === 'POST' && p === `/workspaces/${WS}/files/resolve`) {
      const body = req.postDataJSON() as { candidates?: string[] } | null;
      const hit = (body?.candidates ?? []).find((c) => s.files && Object.hasOwn(s.files, c));
      const payload = hit ? { status: 'resolved', path: hit } : { status: 'not_found', matches: [] };
      return route.fulfill({ status: 200, headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    }
    if (method === 'GET' && p === `/workspaces/${WS}/files/download`) {
      const file = s.files?.[url.searchParams.get('path') || ''];
      if (file) {
        bytesServedAt.set(url.searchParams.get('path')!, Date.now());
        return route.fulfill({ status: 200, headers: { ...headers, 'Content-Type': 'application/octet-stream' }, body: file });
      }
    }
    const hit = patterns.find((x) => (x.method === '*' || x.method === method) && x.re.test(p));
    if (hit) {
      if (typeof hit.value === 'function') return (hit.value as (r: Route) => unknown)(route);
      return route.fulfill({ status: 200, headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify(hit.value) });
    }
    const key = `${method} ${p}`;
    unmocked.set(key, (unmocked.get(key) || 0) + 1);
    return route.fulfill({ status: 404, headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify({ detail: 'not mocked in perf/measure.spec.ts' }) });
  });
  // Fonts answered empty, as the e2e fixtures do, so text never rewraps mid-run.
  await page.route(/^https:\/\/fonts\.(?:googleapis|gstatic)\.com\//, (route) => route.fulfill({ status: 200, contentType: 'text/css', body: '' }));
  return { bytesServedAt };
}

// ---------------------------------------------------------------------------
// Measurement helpers.

interface PhaseResult extends Record<string, unknown> { scenario: string; phase: string }
const results: PhaseResult[] = [];

async function cdpMetrics(cdp: CDPSession): Promise<Record<string, number>> {
  const { metrics } = await cdp.send('Performance.getMetrics');
  return Object.fromEntries(metrics.map((m: { name: string; value: number }) => [m.name, m.value]));
}

async function setup(page: Page, { autoStart = false } = {}): Promise<CDPSession> {
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.addInitScript(installProbe, autoStart);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Performance.enable', { timeDomain: 'threadTicks' });
  if (CPU_RATE > 1) await cdp.send('Emulation.setCPUThrottlingRate', { rate: CPU_RATE });
  return cdp;
}

/**
 * Runs `body` between probe start and stop and records one row. Main-thread
 * time (script, layout, style, all tasks) comes from CDP Performance.getMetrics
 * deltas; it covers the whole renderer main thread, so it includes the probe's
 * own rAF loop (negligible) and, while streaming, nothing of the mock server.
 *
 * For phases that navigate (`navigates: true`), `setup(page, { autoStart: true })`
 * starts the probe inside `addInitScript` on the new document as soon as it is
 * created; calling `__perf.start()` beforehand would hit the previous
 * `about:blank` context (where the init script has not run) and would be wiped
 * by the navigation anyway.
 */
async function phase(
  page: Page,
  cdp: CDPSession,
  scenario: string,
  name: string,
  body: () => Promise<Record<string, unknown> | void>,
  { navigates = false } = {},
): Promise<PhaseResult> {
  if (!navigates) {
    await page.evaluate(() => (window as any).__perf.start());
  }
  const before = await cdpMetrics(cdp);
  const extra = (await body()) || {};
  const after = await cdpMetrics(cdp);
  const probe = await page.evaluate(() => (window as any).__perf.stop());
  const d = (k: string) => Math.max(0, Math.round(((after[k] ?? 0) - (before[k] ?? 0)) * 1000));
  const row: PhaseResult = {
    scenario, phase: name, ...probe,
    scriptMs: d('ScriptDuration'), layoutMs: d('LayoutDuration'), styleMs: d('RecalcStyleDuration'), taskMs: d('TaskDuration'),
    layoutCount: Math.max(0, (after.LayoutCount ?? 0) - (before.LayoutCount ?? 0)),
    ...extra,
  };
  results.push(row);
  const fmt = (k: string) => `${k}=${row[k]}`;
  console.log(`[perf ${LABEL}] ${scenario}/${name}: ${['durationMs', 'fps', 'gapP95', 'gapMax', 'droppedFrames60', 'longTasks', 'longTaskMs', 'totalBlockingMs', 'loafMax', 'inpLikeMs', 'commits', 'scriptMs', 'layoutMs', 'styleMs', 'domNodes'].map(fmt).join(' ')}`);
  for (const [fn, ms] of (probe.loafTopScripts as [string, number][]).slice(0, 5)) console.log(`      loaf script ${String(ms).padStart(6)} ms  ${fn}`);
  return row;
}

function scroller(page: Page) {
  return page.locator('main [data-transcript-content]').locator('xpath=ancestor::div[contains(@class, "overflow-auto")][1]');
}

async function centerOf(page: Page, locator: ReturnType<Page['locator']>) {
  const box = await locator.boundingBox();
  if (!box) throw new Error('scroll target not on screen');
  return { x: Math.round(box.x + box.width / 2), y: Math.round(box.y + box.height / 2) };
}

/** One native scroll gesture (wheel input through the compositor). Positive `dy` scrolls up. */
async function gesture(cdp: CDPSession, at: { x: number; y: number }, dy: number, speed = 2500) {
  await cdp.send('Input.synthesizeScrollGesture', { x: at.x, y: at.y, yDistance: dy, speed, gestureSourceType: 'mouse' });
}

async function scrollTranscript(page: Page, cdp: CDPSession, direction: 'up' | 'down', { maxGestures = 80, waitForPages = false } = {}) {
  const vp = scroller(page);
  const at = await centerOf(page, vp);
  let gestures = 0;
  let stillAtTop = 0;
  for (; gestures < maxGestures; gestures++) {
    const before = await vp.evaluate((el) => ({ top: el.scrollTop, height: el.scrollHeight, max: el.scrollHeight - el.clientHeight }));
    if (direction === 'down' && before.top >= before.max - 2) break;
    if (direction === 'up' && before.top <= 0) {
      if (!waitForPages) break;
      // Paged: an older page may still be coming. Stop after 3 s with no growth.
      await page.waitForTimeout(1000);
      const h = await vp.evaluate((el) => el.scrollHeight);
      if (h === before.height && ++stillAtTop >= 3) break;
      if (h !== before.height) stillAtTop = 0;
      continue;
    }
    await gesture(cdp, at, direction === 'up' ? 3000 : -3000);
  }
  return { gestures, scrollHeight: await vp.evaluate((el) => el.scrollHeight) };
}

async function openThread(page: Page, s: Scenario, waitText: string, query = '') {
  const t0 = Date.now();
  await page.goto(`/chat/t/${TH}${query}`);
  await page.waitForSelector('textarea', { timeout: 60_000 });
  await expect(page.getByText(waitText).first()).toBeAttached({ timeout: 90_000 });
  return { loadMs: Date.now() - t0 };
}

async function streamReplyInto(page: Page, turns: number, reply: string) {
  liveStream = { events: streamEvents(turns, reply, CHUNK_CHARS), delay: CHUNK_MS };
  await page.locator('textarea').fill('Stream a long answer please');
  const sent = Date.now();
  await page.locator('button[aria-label="Send message"]').click();
  // Polled rarely: a textContent walk over a long transcript is itself main-thread work.
  await page.waitForFunction((end) => (document.querySelector('main') || document.body).textContent!.includes(end), END_MARKER, { polling: 1000, timeout: 300_000 });
  const streamedMs = Date.now() - sent;
  await page.waitForTimeout(1500); // typewriter tail and settle animations
  return { events: liveStream.events.length, replyChars: reply.length, streamedMs };
}

function want(name: string) {
  return ONLY.length === 0 || ONLY.includes(name);
}

// ---------------------------------------------------------------------------

// Tests run in file order on one worker (playwright.config.ts); a failed
// scenario does not stop the next one. Each test sets its own timeout below.
test.use({ headless: !process.env.PERF_HEADED });

test('warm-up (dev server compiles modules; not recorded)', async ({ page }) => {
  test.setTimeout(120_000);
  await installMocks(page, { turns: 2 });
  // DALTON-HOOK(perf-streaming): wait for domcontentloaded + bounded goto timeout so warm-up cannot hang on window.load
  await page.goto(`/chat/t/${TH}`, { waitUntil: 'domcontentloaded', timeout: 60_000 });
  await page.waitForSelector('textarea', { timeout: 60_000 });
  await page.waitForTimeout(2000);
});

if (want('chat')) {
  test('1a long chat, whole history loaded: load, scroll, fold toggle', async ({ page }) => {
    test.setTimeout(300_000);
    const s: Scenario = { turns: LONG_TURNS, paged: false };
    await installMocks(page, s);
    const cdp = await setup(page, { autoStart: true });
    await phase(page, cdp, 'chat-whole', 'load', () => openThread(page, s, `Bottom line for turn ${LONG_TURNS}`), { navigates: true });
    await page.waitForTimeout(1000);
    await phase(page, cdp, 'chat-whole', 'scroll-up', () => scrollTranscript(page, cdp, 'up'));
    await phase(page, cdp, 'chat-whole', 'scroll-down', () => scrollTranscript(page, cdp, 'down'));
    const folds = page.locator('[data-turn-fold] button[aria-expanded]');
    const n = await folds.count();
    if (n > 0) {
      const target = folds.nth(Math.floor(n / 2));
      await target.scrollIntoViewIfNeeded();
      await page.waitForTimeout(500);
      await phase(page, cdp, 'chat-whole', 'click-fold-toggle', async () => {
        await target.click();
        await page.waitForTimeout(800);
        await target.click();
        await page.waitForTimeout(800);
        return { foldButtons: n };
      });
    } else {
      console.log('[perf] no turn fold buttons found; skipped click-fold-toggle');
    }
  });

  test('1b long chat, paged history: scroll up through older pages', async ({ page }) => {
    test.setTimeout(300_000);
    const s: Scenario = { turns: LONG_TURNS, paged: true };
    await installMocks(page, s);
    const cdp = await setup(page, { autoStart: true });
    await phase(page, cdp, 'chat-paged', 'load', () => openThread(page, s, `Bottom line for turn ${LONG_TURNS}`), { navigates: true });
    await page.waitForTimeout(1500);
    await phase(page, cdp, 'chat-paged', 'scroll-up-with-page-loads', async () => {
      const r = await scrollTranscript(page, cdp, 'up', { maxGestures: 200, waitForPages: true });
      const reachedFirst = await page.getByText('Bottom line for turn 1:').count();
      return { ...r, reachedFirstTurn: reachedFirst > 0 };
    });
  });
}

if (want('tables')) {
  test('2a markdown tables in history: load and scroll', async ({ page }) => {
    test.setTimeout(300_000);
    const turns = Number(process.env.PERF_TABLE_TURNS || 30);
    const s: Scenario = { turns, paged: false, tableRows: Number(process.env.PERF_TABLE_ROWS || 150) };
    await installMocks(page, s);
    const cdp = await setup(page, { autoStart: true });
    await phase(page, cdp, 'tables-history', 'load', () => openThread(page, s, `Bottom line for turn ${turns}`), { navigates: true });
    await page.waitForTimeout(1000);
    await phase(page, cdp, 'tables-history', 'scroll-up', () => scrollTranscript(page, cdp, 'up'));
    await phase(page, cdp, 'tables-history', 'scroll-down', () => scrollTranscript(page, cdp, 'down'));
  });

  test('2b markdown table streamed (one 300-row table)', async ({ page }) => {
    test.setTimeout(360_000);
    const s: Scenario = { turns: 2 };
    await installMocks(page, s);
    const cdp = await setup(page);
    await openThread(page, s, 'Bottom line for turn 2');
    await page.waitForTimeout(1000);
    const rows = Number(process.env.PERF_STREAM_TABLE_ROWS || 300);
    await phase(page, cdp, 'tables-stream', `stream-${rows}-row-table`, () => streamReplyInto(page, s.turns, streamReply(0, { tableRows: rows })));
  });
}

if (want('xlsx')) {
  test('3 Excel preview: open, scroll grid, click cell, arrow keys', async ({ page }) => {
    test.setTimeout(240_000);
    const file = `data/prices_${XLSX_ROWS}.xlsx`;
    const bytes = await buildWorkbook(XLSX_ROWS, XLSX_COLS);
    if (process.env.PERF_DUMP_FIXTURES) {
      fs.mkdirSync(path.resolve('perf-results/fixtures'), { recursive: true });
      fs.writeFileSync(path.resolve('perf-results/fixtures', path.basename(file)), bytes);
    }
    const s: Scenario = { turns: 2, files: { [file]: bytes } };
    const { bytesServedAt } = await installMocks(page, s);
    const cdp = await setup(page, { autoStart: true });
    const lastShown = Math.min(XLSX_ROWS + 1, 500); // MAX_PREVIEW_ROWS in viewers/excel/parse.ts (row 1 is the header)
    await phase(page, cdp, 'xlsx', 'open-file-deep-link', async () => {
      const t0 = Date.now();
      await page.goto(`/chat/t/${TH}?file=${encodeURIComponent(file)}`);
      await expect(page.locator(`.excel-grid [data-ref="A${lastShown}"]`)).toBeAttached({ timeout: 120_000 });
      const ready = Date.now();
      const served = bytesServedAt.get(file);
      return { xlsxBytes: bytes.length, pageToGridMs: ready - t0, bytesToGridMs: served ? ready - served : null, cells: await page.locator('.excel-grid td').count() };
    }, { navigates: true });
    await page.waitForTimeout(1000);
    const grid = page.locator('.excel-table-wrapper');
    const at = await centerOf(page, grid);
    await phase(page, cdp, 'xlsx', 'scroll-grid', async () => {
      for (let i = 0; i < 6; i++) await gesture(cdp, at, -3000);
      for (let i = 0; i < 6; i++) await gesture(cdp, at, 3000);
    });
    const clickRow = Math.min(250, Math.max(2, Math.floor(lastShown / 2)));
    const cell = page.locator(`.excel-grid [data-ref="C${clickRow}"]`);
    await cell.scrollIntoViewIfNeeded();
    await page.waitForTimeout(300);
    await phase(page, cdp, 'xlsx', 'click-cell', async () => {
      await cell.click();
      await page.waitForTimeout(600);
    });
    await phase(page, cdp, 'xlsx', 'arrow-down-x10', async () => {
      for (let i = 0; i < 10; i++) { await page.keyboard.press('ArrowDown'); await page.waitForTimeout(120); }
      await page.waitForTimeout(400);
    });
  });
}

if (want('stream')) {
  test('4a streaming ~2000 tokens into a short thread', async ({ page }) => {
    test.setTimeout(240_000);
    const s: Scenario = { turns: 2 };
    await installMocks(page, s);
    const cdp = await setup(page);
    await openThread(page, s, 'Bottom line for turn 2');
    await page.waitForTimeout(1000);
    await phase(page, cdp, 'stream-short-history', 'stream', () => streamReplyInto(page, s.turns, streamReply(STREAM_TOKENS)));
  });

  test('4b streaming ~2000 tokens into a 400-message thread', async ({ page }) => {
    test.setTimeout(360_000);
    const s: Scenario = { turns: LONG_TURNS, paged: false };
    await installMocks(page, s);
    const cdp = await setup(page);
    await openThread(page, s, `Bottom line for turn ${LONG_TURNS}`);
    await page.waitForTimeout(1500);
    await phase(page, cdp, 'stream-long-history', 'stream', () => streamReplyInto(page, s.turns, streamReply(STREAM_TOKENS)));
  });
}

test.afterAll(() => {
  if (unmocked.size) {
    console.log('[perf] API calls with no mock (answered 404); add them to restTable() if a page misbehaves:');
    for (const [k, n] of [...unmocked].sort((a, b) => b[1] - a[1])) console.log(`    ${String(n).padStart(4)}  ${k}`);
  }
  if (!results.length) return;
  const dir = path.resolve('perf-results');
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, `measure-${LABEL}-${Date.now()}.json`);
  fs.writeFileSync(file, JSON.stringify({
    label: LABEL,
    at: new Date().toISOString(),
    config: {
      cpuRate: CPU_RATE, turns: LONG_TURNS, streamTokens: STREAM_TOKENS, chunkChars: CHUNK_CHARS, chunkMs: CHUNK_MS,
      xlsxRows: XLSX_ROWS, xlsxCols: XLSX_COLS, turnDisplay: TURN_DISPLAY || 'default',
      build: process.env.PERF_BUILD ? 'production' : 'dev', dalton: process.env.PERF_DALTON !== '0', headed: !!process.env.PERF_HEADED,
    },
    unmocked: [...unmocked],
    results,
  }, null, 2));
  console.log(`[perf] wrote ${file}`);
});
