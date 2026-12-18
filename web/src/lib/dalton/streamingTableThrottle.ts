import { useEffect, useRef, useState } from 'react';

/** Body-row threshold above which a large GFM table throttles live re-parses. */
export const LARGE_TABLE_MIN_ROWS = 50;
/** Floor and ceiling for the adaptive re-parse interval of a large streaming table. */
export const LARGE_TABLE_MIN_THROTTLE_MS = 200;
export const LARGE_TABLE_MAX_THROTTLE_MS = 800;

// GFM table delimiter row: one or more `---` / `:---:` cells separated by pipes.
const TABLE_DELIMITER_RE = /^[ \t]*\|?[ \t]*:?-{1,}:?[ \t]*(?:\|[ \t]*:?-{1,}:?[ \t]*)+\|?[ \t]*$/;
const SINGLE_COL_DELIMITER_RE = /^[ \t]*\|[ \t]*:?-{1,}:?[ \t]*\|[ \t]*$/;

function isDelimiterRow(line: string): boolean {
  return TABLE_DELIMITER_RE.test(line) || SINGLE_COL_DELIMITER_RE.test(line);
}

/**
 * Counts data rows in a GFM table ending `block`, or 0 when `block` does not
 * end with a GFM table. Walks backward from the end without allocating a split
 * array so non-table blocks return in O(1).
 */
export function countTrailingTableRows(block: string): number {
  let end = block.length;
  // Skip trailing blank lines that `splitMarkdownBlocks` attaches to the block before them.
  while (end > 0) {
    const nl = block.lastIndexOf('\n', end - 1);
    const start = nl + 1;
    let lineEnd = end;
    if (lineEnd > start && block.charCodeAt(lineEnd - 1) === 13) lineEnd--;
    if (block.slice(start, lineEnd).trim().length > 0) break;
    end = nl === -1 ? 0 : nl;
  }

  let dataRows = 0;
  let foundDelimiter = false;
  while (end > 0) {
    const nl = block.lastIndexOf('\n', end - 1);
    const start = nl + 1;
    let lineEnd = end;
    if (lineEnd > start && block.charCodeAt(lineEnd - 1) === 13) lineEnd--;
    const line = block.slice(start, lineEnd);
    if (!line.includes('|')) return 0;
    if (isDelimiterRow(line)) {
      foundDelimiter = true;
      end = nl === -1 ? 0 : nl;
      break;
    }
    dataRows++;
    end = nl === -1 ? 0 : nl;
  }

  if (!foundDelimiter || end === 0) return 0;
  // Verify a header row containing `|` sits immediately above the delimiter row.
  const nl = block.lastIndexOf('\n', end - 1);
  const start = nl + 1;
  let lineEnd = end;
  if (lineEnd > start && block.charCodeAt(lineEnd - 1) === 13) lineEnd--;
  const header = block.slice(start, lineEnd);
  return header.includes('|') ? dataRows : 0;
}

/**
 * Adaptive throttle interval for a live streaming table block. Returns 0 when
 * the table has `LARGE_TABLE_MIN_ROWS` or fewer data rows (no throttling).
 * Scales from 200 ms at 51 rows up to 800 ms at ~250+ rows so heavy tables
 * batch rows per parse without creating a large catch-up burst.
 */
export function largeTableThrottleMs(dataRows: number): number {
  if (dataRows <= LARGE_TABLE_MIN_ROWS) return 0;
  return Math.min(
    LARGE_TABLE_MAX_THROTTLE_MS,
    LARGE_TABLE_MIN_THROTTLE_MS + (dataRows - LARGE_TABLE_MIN_ROWS) * 3,
  );
}

export interface ThrottledTableBlock {
  source: string;
  fresh: string;
  /**
   * True whenever the block is a >50-row GFM table (both while live and after
   * settling). Keeping ReactMarkdown's key stable across the live -> settled
   * transition prevents unmounting and remounting thousands of table cells and
   * forcing a synchronous TableScroller reflow at stream/block end.
   */
  keepStableKey: boolean;
}

/**
 * Throttles re-parsing of a live Markdown block ending in a >50-row GFM table.
 * - While live and >50 rows, commits at most once per `largeTableThrottleMs`
 *   with a trailing timer so the latest rows always flush.
 * - Keeps `keepStableKey = true` and suppresses per-cell reveal fade (`fresh = ''`)
 *   for >50-row tables so neither block-end nor reveal-settle remounts or
 *   re-parses the entire 300-row table.
 * - Once `live` turns false (streaming ends or a new block opens after the
 *   table), returns the complete `source` synchronously on the same render.
 */
export function useThrottledLargeTableBlock(
  source: string,
  fresh: string,
  live: boolean,
  openFence: number,
): ThrottledTableBlock {
  const rawRows = openFence < 0 ? countTrailingTableRows(source) : 0;
  // Latch large-table state for this block once >50 rows are reached so partial
  // streaming lines (e.g. GFM tables omitting leading `|` before the first `|`
  // of a new row arrives) never toggle throttling or `keepStableKey` off and
  // remount the entire table mid-stream or at settle.
  const [latchedRows, setLatchedRows] = useState(0);
  let tableRows = rawRows;
  if (rawRows > LARGE_TABLE_MIN_ROWS && rawRows > latchedRows) {
    setLatchedRows(rawRows);
    tableRows = rawRows;
  } else if (latchedRows > LARGE_TABLE_MIN_ROWS) {
    tableRows = Math.max(rawRows, latchedRows);
  }
  const isLargeTable = tableRows > LARGE_TABLE_MIN_ROWS;
  const delayMs = live && isLargeTable ? largeTableThrottleMs(tableRows) : 0;
  const isThrottled = delayMs > 0;
  const effectiveFresh = isLargeTable ? '' : fresh;

  const [shownSource, setShownSource] = useState<string | null>(null);
  const latestSourceRef = useRef(source);
  const lastCommitAtRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Sync entering/exiting throttled mode in render (leading-edge display on
  // crossing 50 rows, immediate synchronous flush on stream/block end).
  let activeSource = shownSource;
  if (isThrottled && shownSource === null) {
    activeSource = source;
    setShownSource(source);
  } else if (!isThrottled && shownSource !== null) {
    activeSource = null;
    setShownSource(null);
  }

  useEffect(() => {
    latestSourceRef.current = source;
    if (!isThrottled) {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      lastCommitAtRef.current = 0;
      return;
    }

    if (lastCommitAtRef.current === 0) {
      lastCommitAtRef.current = Date.now();
      return;
    }
    if (activeSource === source) {
      return;
    }
    if (timerRef.current !== null) return;

    const remaining = Math.max(0, delayMs - (Date.now() - lastCommitAtRef.current));
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      lastCommitAtRef.current = Date.now();
      const latest = latestSourceRef.current;
      setShownSource((prev) => (prev === latest ? prev : latest));
    }, remaining);
  }, [source, isThrottled, delayMs, activeSource]);

  useEffect(() => () => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  if (!isThrottled) {
    return { source, fresh: effectiveFresh, keepStableKey: isLargeTable };
  }
  return { source: activeSource!, fresh: '', keepStableKey: true };
}
