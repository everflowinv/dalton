// DALTON-HOOK(perf-streaming): unit tests for large streaming GFM table throttling
import { describe, it, expect, vi, afterEach } from 'vitest';
import { act, render } from '@testing-library/react';
import type { Root } from 'hast';
import {
  countTrailingTableRows,
  largeTableThrottleMs,
  LARGE_TABLE_MIN_ROWS,
  LARGE_TABLE_MIN_THROTTLE_MS,
  LARGE_TABLE_MAX_THROTTLE_MS,
} from '@/lib/dalton/streamingTableThrottle';

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'dark', setTheme: () => {} }),
}));

import Markdown, { type RehypePlugins } from '../../Markdown';
import { REVEAL_SETTLE_MS } from '../../../utils/revealFade';

function buildTable(rows: number): string {
  const lines = ['| Ticker | Price | Change |', '|---|---:|---:|'];
  for (let i = 1; i <= rows; i++) {
    lines.push(`| TKR-${i} | ${(100 + i * 0.5).toFixed(2)} | +${(i % 10).toFixed(1)}% |`);
  }
  return lines.join('\n') + '\n';
}

describe('streamingTableThrottle helpers', () => {
  it('counts trailing GFM table data rows and ignores non-tables', () => {
    expect(countTrailingTableRows('Plain paragraph\nwith lines\n')).toBe(0);
    expect(countTrailingTableRows('| only header |\n')).toBe(0);
    expect(countTrailingTableRows(buildTable(10))).toBe(10);
    expect(countTrailingTableRows(buildTable(50))).toBe(50);
    expect(countTrailingTableRows(buildTable(60) + '\n')).toBe(60);
    expect(countTrailingTableRows('Intro\n' + buildTable(55))).toBe(55);
    // Pipe-less outer GFM table
    const bare = ['A | B', '--- | ---', ...Array.from({ length: 52 }, (_, i) => `x${i} | y${i}`)].join('\n');
    expect(countTrailingTableRows(bare)).toBe(52);
  });

  it('returns 0 throttle for tables at or below the 50-row threshold and scales above it', () => {
    expect(largeTableThrottleMs(0)).toBe(0);
    expect(largeTableThrottleMs(LARGE_TABLE_MIN_ROWS)).toBe(0);
    expect(largeTableThrottleMs(LARGE_TABLE_MIN_ROWS + 1)).toBeGreaterThanOrEqual(LARGE_TABLE_MIN_THROTTLE_MS);
    expect(largeTableThrottleMs(300)).toBe(LARGE_TABLE_MAX_THROTTLE_MS);
  });
});

describe('Markdown large streaming table throttle', () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('throttles re-parses and keeps the table mounted while streaming >50 rows, then renders complete output on end', () => {
    vi.useFakeTimers();
    const onParse = vi.fn<(tree: Root) => void>();
    const rehypeAfter: RehypePlugins = [() => (tree: Root) => { onParse(tree); }];

    const totalRows = 120;
    const header = '| Ticker | Price | Change |\n|---|---:|---:|\n';
    const rowLines = Array.from(
      { length: totalRows },
      (_, i) => `| TKR-${i + 1} | ${(100 + (i + 1) * 0.5).toFixed(2)} | +${((i + 1) % 10).toFixed(1)}% |\n`,
    );

    // Mount with 50 completed rows (at threshold, unthrottled).
    let content = header + rowLines.slice(0, 50).join('');
    const view = render(
      <Markdown variant="chat" content={content} streaming rehypeAfter={rehypeAfter} />,
    );
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(50);

    // Cross into >50 rows (row 51) — enters throttled mode and keeps one stable <table>.
    content += rowLines[50];
    act(() => {
      view.rerender(<Markdown variant="chat" content={content} streaming rehypeAfter={rehypeAfter} />);
    });
    const tableDuringStream = view.container.querySelector('table');
    expect(tableDuringStream).not.toBeNull();
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(51);

    onParse.mockClear();
    let chunkCount = 0;

    // Stream rows 52..120 in small sub-row chunks (3 chunks per row, 40ms per chunk = 120ms/row).
    for (let r = 51; r < totalRows; r++) {
      const line = rowLines[r];
      const cut1 = Math.floor(line.length / 3);
      const cut2 = Math.floor((line.length * 2) / 3);
      for (const piece of [line.slice(0, cut1), line.slice(cut1, cut2), line.slice(cut2)]) {
        content += piece;
        chunkCount++;
        act(() => {
          vi.advanceTimersByTime(40);
          view.rerender(<Markdown variant="chat" content={content} streaming rehypeAfter={rehypeAfter} />);
        });
      }
    }

    // Parse count must be dramatically lower than both chunk count (207) and row count (69).
    const streamingParses = onParse.mock.calls.length;
    expect(chunkCount).toBe(69 * 3);
    expect(streamingParses).toBeGreaterThan(0);
    expect(streamingParses).toBeLessThan(35);
    // The <table> element was reconciled in place rather than remounted on every row.
    expect(view.container.querySelector('table')).toBe(tableDuringStream);

    // End streaming: must synchronously render all 120 rows immediately WITHOUT remounting <table>.
    act(() => {
      view.rerender(<Markdown variant="chat" content={content} streaming={false} rehypeAfter={rehypeAfter} />);
    });
    expect(view.container.querySelector('table')).toBe(tableDuringStream);
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(totalRows);
    expect(view.container.textContent).toContain(`TKR-${totalRows}`);

    // Settling reveal fade must NOT trigger an extra full-table re-parse.
    const parsesAfterEnd = onParse.mock.calls.length;
    act(() => {
      vi.advanceTimersByTime(REVEAL_SETTLE_MS);
    });
    expect(onParse.mock.calls.length).toBe(parsesAfterEnd);
    const settled = render(<Markdown variant="chat" content={content} streaming={false} />);
    expect(view.container.innerHTML.replaceAll(' style=""', '')).toBe(
      settled.container.innerHTML.replaceAll(' style=""', ''),
    );
    settled.unmount();
    view.unmount();
  });

  it('flushes immediately when a new block opens after a large streaming table', () => {
    vi.useFakeTimers();
    const fullTable = buildTable(80);
    const view = render(<Markdown variant="chat" content={buildTable(55)} streaming />);
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(55);

    // Push remaining rows within the throttle window — held until timer or block completion.
    act(() => {
      view.rerender(<Markdown variant="chat" content={fullTable} streaming />);
    });
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(55);

    // A blank line + new paragraph splits the table into a non-live block, flushing all 80 rows at once.
    act(() => {
      view.rerender(<Markdown variant="chat" content={`${fullTable}\nFollowing paragraph.`} streaming />);
    });
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(80);
    expect(view.container.textContent).toContain('Following paragraph.');
    view.unmount();
  });

  it('keeps throttling latched and never remounts when a pipe-less leading-edge GFM table streams partial rows without pipes', () => {
    vi.useFakeTimers();
    const onParse = vi.fn<(tree: Root) => void>();
    const rehypeAfter: RehypePlugins = [() => (tree: Root) => { onParse(tree); }];

    const header = 'Ticker | Price | Change\n--- | ---: | ---:\n';
    const bareRow = (i: number) => `TKR-${i} | ${(100 + i).toFixed(2)} | +1.0%\n`;
    let content = header + Array.from({ length: 51 }, (_, i) => bareRow(i + 1)).join('');

    const view = render(
      <Markdown variant="chat" content={content} streaming rehypeAfter={rehypeAfter} />,
    );
    const tableBefore = view.container.querySelector('table');
    expect(tableBefore).not.toBeNull();
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(51);

    onParse.mockClear();
    let chunks = 0;

    // Stream rows 52..90 starting each row with a leading cell chunk that contains NO `|` yet.
    for (let r = 52; r <= 90; r++) {
      const pieces = [`TKR-${r}`, ` | ${(100 + r).toFixed(2)}`, ' | +1.0%\n'];
      for (const piece of pieces) {
        content += piece;
        chunks++;
        act(() => {
          vi.advanceTimersByTime(40);
          view.rerender(<Markdown variant="chat" content={content} streaming rehypeAfter={rehypeAfter} />);
        });
        // Table DOM element must NEVER unmount/remount on partial pipe-less row chunks.
        expect(view.container.querySelector('table')).toBe(tableBefore);
      }
    }

    // Throttle remained latched across pipe-less chunks (parses << chunks).
    expect(chunks).toBe(39 * 3);
    expect(onParse.mock.calls.length).toBeLessThan(25);

    // Stream end flushes all 90 rows synchronously without remounting the table.
    act(() => {
      view.rerender(<Markdown variant="chat" content={content} streaming={false} rehypeAfter={rehypeAfter} />);
    });
    expect(view.container.querySelector('table')).toBe(tableBefore);
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(90);
    expect(view.container.textContent).toContain('TKR-90');

    view.unmount();
  });
});
