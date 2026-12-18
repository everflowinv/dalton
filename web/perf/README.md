# Responsiveness measurements (`perf/measure.spec.ts`)

Measures four scenarios against a local dev or preview server with every API
call mocked (no backend, no production URL): a long chat, large tables, the
Excel preview, and a streaming reply. It is separate from the streaming
benchmarks in `e2e/perf/` (those cover one short thread; this adds long
history, tables and xlsx) and is not picked up by `pnpm test` or
`pnpm test:e2e`.

## Run

From `web/`, after `pnpm install` and `pnpm exec playwright install chromium`:

```bash
# Production bundle (numbers worth comparing), Dalton UI, headed on a real display:
PERF_BUILD=1 PERF_HEADED=1 PERF_LABEL=baseline pnpm exec playwright test -c perf/playwright.config.ts

# Quicker look on the dev server (slower, dev React; fine for finding hotspots):
pnpm exec playwright test -c perf/playwright.config.ts

# One scenario only (chat, tables, xlsx, stream; comma list):
PERF_ONLY=xlsx pnpm exec playwright test -c perf/playwright.config.ts
```

Ports 5189 (app) and 4290 (mock API) must be free; change them with
`PERF_APP_PORT` / `PERF_API_PORT`. Each run prints one line per phase and
writes `perf-results/measure-<label>-<timestamp>.json` with every number,
the run's config and the list of API calls that had no mock. A
`PERF_BUILD=1` run builds into `dist-perf/measure-<dalton|oss>/` (git-ignored);
delete it afterwards.

If an external timeout kills Playwright before it shuts down its `webServer`,
the Vite dev/preview process may stay bound to `PERF_APP_PORT` (default `5189`)
and cause the next run to fail with port-in-use. Run from this lane's `web/`
directory to stop only the listener belonging to this lane:

```bash
for pid in $(lsof -nP -iTCP:"${PERF_APP_PORT:-5189}" -sTCP:LISTEN -t 2>/dev/null); do
  cwd=$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')
  [ "$cwd" = "$(pwd -P)" ] && kill "$pid"
done
```

## Scenarios and phases

| Test | Data | Phases |
|---|---|---|
| 1a long chat, whole history | 200 turns = 400 messages (prose, lists, every 3rd reply a 30-line Python fence, every 4th a 12-row table, 1-3 tool calls per turn), replay returned whole | `load`, `scroll-up`, `scroll-down`, `click-fold-toggle` (open and close a turn's work) |
| 1b long chat, paged | same thread, replay honours `limit`/`before_turn` like the server (20 turns per page) | `load`, `scroll-up-with-page-loads` (older pages prepend while scrolling) |
| 2a tables in history | 30 turns, each reply holding a 150-row × 8-column table | `load`, `scroll-up`, `scroll-down` |
| 2b streamed table | one reply that is a 300-row table, streamed ~4 chars per event | `stream-300-row-table` |
| 3 Excel preview | 2,000 rows × 20 columns xlsx (text, dates, number formats, formulas with cached values), opened by `?file=` deep link | `open-file-deep-link`, `scroll-grid`, `click-cell`, `arrow-down-x10` |
| 4a stream, short thread | ~2,000 tokens of mixed markdown into a 2-turn thread | `stream` |
| 4b stream, long thread | the same reply into the 400-message thread | `stream` |

Scrolling uses Chrome's native scroll gesture (`Input.synthesizeScrollGesture`,
3,000 px at 2,500 px/s per gesture), so it goes through the same input and
compositor path as a wheel.

## Metrics

| Field | Meaning |
|---|---|
| `fps`, `gapP50`, `gapP95`, `gapMax` | requestAnimationFrame rate and the gap between frames (ms). 16.7 ms is a 60 Hz frame. Headless Chromium has no vsync, so compare headed runs with headed runs. |
| `droppedFrames60` | Frames a 60 Hz display would have missed: each gap counts `round(gap / 16.7) - 1`. |
| `framesOver50` | Frames that took longer than 50 ms: a visible hitch. |
| `longTasks`, `longTaskMs`, `longTaskMax` | Main-thread tasks over 50 ms (Long Tasks API): count, total and worst. |
| `totalBlockingMs` | Sum of `(task - 50 ms)` over long tasks: how long input would have waited. |
| `loafs`, `loafMax`, `loafBlockingMs`, `loafTopScripts` | Long Animation Frames (frames over 50 ms) and the functions/files that ran in them, summed per function. This is where a slow phase points at code; on the dev server the files are source paths. |
| `inpLikeMs`, `interactions` | Event Timing entries for real input (click, keydown, pointer): `duration` = input delay + processing + until the next paint, rounded to 8 ms, the data INP is computed from. `inpLikeMs` is the worst one in the phase. Under 200 ms is "good" by the INP definition. |
| `commits` | React commits during the phase (counted through the DevTools hook). |
| `scriptMs`, `layoutMs`, `styleMs`, `taskMs`, `layoutCount` | Main-thread time spent in JavaScript, layout, style recalculation and all tasks, from CDP `Performance.getMetrics` deltas over the phase. |
| `domNodes` | Elements in the document when the phase ended. |
| `loadMs`, `pageToGridMs`, `bytesToGridMs` | Wall time from navigation to the content being present; for xlsx also from the moment the mock served the bytes to the grid's last row being in the DOM (parse + render). |
| `streamedMs`, `events`, `replyChars` | Wall time from Send to the reply's end marker, and the stream's size. |

## Flags

| Flag | Default | Effect |
|---|---|---|
| `PERF_BUILD=1` | off | Serve a production build (`vite build` + `vite preview`) instead of the dev server. Use for numbers. |
| `PERF_UNMINIFIED=1` | off | With `PERF_BUILD`, keep function names readable in `loafTopScripts`. |
| `PERF_HEADED=1` | off | Run on the real display (vsync-bound frame rate). |
| `PERF_CPU` | 4 | CPU throttling rate, applied before the page loads (1 = none). |
| `PERF_DALTON=0` | on | Build without `VITE_DALTON_UI` (upstream UI). |
| `PERF_LABEL` | git short sha | Name the run is filed under. |
| `PERF_ONLY` | all | `chat`, `tables`, `xlsx`, `stream`, comma separated. |
| `PERF_TURNS` | 200 | Turns in the long thread (messages = 2 × turns). |
| `PERF_TURN_DISPLAY=verbose` | account default | Unfold every finished turn's work (more DOM). |
| `PERF_STREAM_TOKENS` | 2000 | Length of the streamed reply (≈4 chars per token). |
| `PERF_CHUNK_CHARS` / `PERF_CHUNK_MS` | 4 / 10 | Characters per SSE event and the gap between events. |
| `PERF_TABLE_TURNS` / `PERF_TABLE_ROWS` | 30 / 150 | Tables-in-history size. |
| `PERF_STREAM_TABLE_ROWS` | 300 | Rows of the streamed table. |
| `PERF_XLSX_ROWS` / `PERF_XLSX_COLS` | 2000 / 20 | Workbook size (the viewer shows at most 500 rows, but parses all). |
| `PERF_DUMP_FIXTURES=1` | off | Also write the generated xlsx to `perf-results/fixtures/`. |

## Files

- `measure.spec.ts`: scenarios, the mock API (route interception plus a small SSE server for the send stream) and the result file.
- `probe.ts`: the in-page probe (frames, long tasks, LoAF, Event Timing, React commits).
- `fixtures/conversation.ts`: the synthetic thread, its replay stream and the streamed reply.
- `fixtures/workbook.ts`: the generated xlsx.
- `playwright.config.ts`: the server this folder runs against.

If a page shows an error or a scenario times out, read the "API calls with no
mock" list printed at the end: a Dalton build may ask for endpoints the e2e
defaults do not cover; add them to `restTable()` in `measure.spec.ts`.
