import React from 'react';
import { render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useLocation } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { useSettledServerPacks } from '@/hooks/useServerPacks';

const serverPacksState = vi.hoisted(() => ({
  settled: undefined as ReturnType<typeof useSettledServerPacks>,
}));

vi.mock('@/hooks/useServerPacks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useServerPacks')>();
  return {
    ...actual,
    useSettledServerPacks: () => serverPacksState.settled,
  };
});

vi.mock('virtual:packs/chatView', async () => {
  const { PanelChartProvider } = await import('@/packs/finance/chat/PanelChartProvider');
  return {
    default: [{ pack: 'finance', part: { Provider: PanelChartProvider } }],
  };
});

vi.mock('../viewers/InlineWidget', () => ({
  default: ({ title }: { title: string }) => <div data-testid="mock-inline-widget">{title}</div>,
}));

import {
  clearShowRequest,
  getShowLayersRequest,
} from '@/pages/MarketView/stores/layerViewStore';
import { chartKeyFor } from '@/lib/bars/chartId';
import {
  parseChartDeepLinkParam,
  useChartDeepLinks,
} from '@/packs/finance/dalton/useChartDeepLinks';
import type { PackTarget } from '@/packs/slots/filePanel';
import { PackChatProviders } from '../chatView/packProviders';
import { createSendContext } from '../chatView/sendContext';
import { useChannelDeepLinks } from '../chatView/useChannelDeepLinks';
import { ProjectedSegments } from '../messageList/__tests__/projected';

function WidgetDeepLinksHost() {
  const location = useLocation();
  useChannelDeepLinks({
    active: true,
    messagesDeps: 1,
  });

  // Render real MessageContentSegments with the internal `widget-${artifactId}` segment key
  // produced by both live streaming (`mainEventHandlers.ts`) and history replay (`historyHandlers.ts`).
  return (
    <div>
      <span data-testid="loc-search">{location.search}</span>
      <ProjectedSegments
        segments={[{ type: 'html_widget', widgetId: 'widget-widget_abc123', order: 1 }]}
        reasoningProcesses={{}}
        toolCallProcesses={{}}
        subagentTasks={{}}
        htmlWidgetProcesses={{
          'widget-widget_abc123': {
            html: '<div>Interactive Widget</div>',
            title: 'Valuation Table',
          },
        }}
      />
    </div>
  );
}

function ChartDeepLinksHost({
  workspaceId,
  onOpenPackTab,
}: {
  workspaceId: string;
  onOpenPackTab: (target: PackTarget) => void;
}) {
  const location = useLocation();
  useChartDeepLinks({ workspaceId, onOpenPackTab });
  return <span data-testid="loc-search">{location.search}</span>;
}

function LocationProbe({ testId }: { testId: string }) {
  const location = useLocation();
  return <span data-testid={testId}>{location.search}</span>;
}

describe('ChatView channel deep links (?chart=&layer= and ?widget=)', () => {
  beforeEach(() => {
    serverPacksState.settled = undefined;
    const req = getShowLayersRequest();
    if (req) clearShowRequest(req.seq);
  });

  it('parses ?chart=NVDA:1day&layer=layer-1 via useChartDeepLinks, focuses layer, opens chart pack tab, and clears query params', async () => {
    expect(parseChartDeepLinkParam('NVDA:1day')).toEqual({ symbol: 'NVDA', timeframe: '1day' });
    expect(parseChartDeepLinkParam('AAPL')).toEqual({ symbol: 'AAPL', timeframe: '1day' });
    expect(parseChartDeepLinkParam('   ')).toBeNull();

    const onOpenPackTab = vi.fn();
    const { getByTestId } = render(
      <MemoryRouter initialEntries={['/chat/t/thread-1?chart=NVDA%3A1day&layer=layer-1&keep=1']}>
        <ChartDeepLinksHost workspaceId="ws-1" onOpenPackTab={onOpenPackTab} />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(onOpenPackTab).toHaveBeenCalledWith({
        kind: 'pack',
        packKind: 'chart',
        ask: {
          symbol: 'NVDA',
          timeframe: '1day',
          workspaceId: 'ws-1',
        },
      });
    });

    const req = getShowLayersRequest();
    expect(req).not.toBeNull();
    expect(req?.key).toBe(chartKeyFor('ws-1', 'NVDA', '1day'));
    expect(req?.layerIds).toEqual(['layer-1']);
    await waitFor(() => {
      expect(getByTestId('loc-search').textContent).toBe('?keep=1');
    });
  });

  it('wires PackChatProviders so pending/empty server packs preserve URL and only the active thread consumes it once finance is offered', async () => {
    const url = '/chat/t/thread-1?chart=NVDA%3A1day&layer=layer-1&keep=1';
    const onOpenBg = vi.fn();
    const onOpenFg = vi.fn();
    const composer = { current: null };

    // 1. Pending server packs (undefined): URL preserved.
    serverPacksState.settled = undefined;
    const pendingRender = render(
      <MemoryRouter initialEntries={[url]}>
        <PackChatProviders composer={composer} sendContext={createSendContext()} active workspaceId="ws-1" onOpenPackTab={onOpenFg}>
          <LocationProbe testId="pending-search" />
        </PackChatProviders>
      </MemoryRouter>,
    );
    await Promise.resolve();
    expect(onOpenFg).not.toHaveBeenCalled();
    expect(getShowLayersRequest()).toBeNull();
    expect(pendingRender.getByTestId('pending-search').textContent).toBe('?chart=NVDA%3A1day&layer=layer-1&keep=1');
    pendingRender.unmount();

    // 2. Empty server packs ([]): URL preserved.
    serverPacksState.settled = new Set();
    const emptyRender = render(
      <MemoryRouter initialEntries={[url]}>
        <PackChatProviders composer={composer} sendContext={createSendContext()} active workspaceId="ws-1" onOpenPackTab={onOpenFg}>
          <LocationProbe testId="empty-search" />
        </PackChatProviders>
      </MemoryRouter>,
    );
    await Promise.resolve();
    expect(onOpenFg).not.toHaveBeenCalled();
    expect(getShowLayersRequest()).toBeNull();
    expect(emptyRender.getByTestId('empty-search').textContent).toBe('?chart=NVDA%3A1day&layer=layer-1&keep=1');
    emptyRender.unmount();

    // 3. Finance offered: background thread stays idle; only active thread opens chart and focuses layer.
    serverPacksState.settled = new Set(['finance']);
    const offeredRender = render(
      <MemoryRouter initialEntries={[url]}>
        <PackChatProviders composer={composer} sendContext={createSendContext()} active={false} workspaceId="ws-bg" onOpenPackTab={onOpenBg}>
          <span />
        </PackChatProviders>
        <PackChatProviders composer={composer} sendContext={createSendContext()} active workspaceId="ws-1" onOpenPackTab={onOpenFg}>
          <LocationProbe testId="offered-search" />
        </PackChatProviders>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(onOpenFg).toHaveBeenCalledWith({
        kind: 'pack',
        packKind: 'chart',
        ask: { symbol: 'NVDA', timeframe: '1day', workspaceId: 'ws-1' },
      });
    });
    expect(onOpenBg).not.toHaveBeenCalled();
    expect(getShowLayersRequest()?.key).toBe(chartKeyFor('ws-1', 'NVDA', '1day'));
    expect(getShowLayersRequest()?.layerIds).toEqual(['layer-1']);
    await waitFor(() => {
      expect(offeredRender.getByTestId('offered-search').textContent).toBe('?keep=1');
    });
  });

  it('locates [data-widget-id] for ?widget=widget_abc123, scrolls into view, highlights card, clears query param, and removes highlight after 3s', async () => {
    const scrollIntoView = vi.fn();
    HTMLElement.prototype.scrollIntoView = scrollIntoView;
    const setTimeoutSpy = vi.spyOn(window, 'setTimeout');
    const clearTimeoutSpy = vi.spyOn(window, 'clearTimeout');

    try {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const { container, getByTestId } = render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={['/chat/t/thread-1?widget=widget_abc123']}>
            <WidgetDeepLinksHost />
          </MemoryRouter>
        </QueryClientProvider>,
      );

      await waitFor(() => {
        expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth', block: 'center' });
      });

      const el = container.querySelector('[data-widget-id="widget_abc123"]') as HTMLElement | null;
      expect(el).not.toBeNull();
      expect(el?.getAttribute('data-deep-link-highlighted')).toBe('true');
      expect(el?.style.outline).toContain('2px solid');

      await waitFor(() => {
        expect(getByTestId('loc-search').textContent).toBe('');
      });

      // The 3000ms highlight restore timer MUST NOT have been cancelled by the URL cleanup navigation
      const highlightCallIndex = setTimeoutSpy.mock.calls.findIndex((c) => c[1] === 3000);
      expect(highlightCallIndex).toBeGreaterThanOrEqual(0);
      const timerId = setTimeoutSpy.mock.results[highlightCallIndex]?.value;
      const wasCancelledOnNav = clearTimeoutSpy.mock.calls.some((c) => c[0] === timerId);
      expect(wasCancelledOnNav).toBe(false);

      // Firing the timer callback clears the highlight attribute and restores inline styles
      const restoreCb = setTimeoutSpy.mock.calls[highlightCallIndex]?.[0];
      expect(typeof restoreCb).toBe('function');
      (restoreCb as () => void)();
      expect(el?.getAttribute('data-deep-link-highlighted')).toBeNull();
      expect(el?.style.outline).toBe('');
    } finally {
      setTimeoutSpy.mockRestore();
      clearTimeoutSpy.mockRestore();
    }
  });
});
