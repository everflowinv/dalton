import { useEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router';
import { chartKeyFor } from '@/lib/bars/chartId';
import { requestShowLayers } from '@/pages/MarketView/stores/layerViewStore';
import type { PackTarget } from '@/packs/slots/filePanel';

/**
 * Parse a `?chart=<chartId>` query parameter (e.g. `NVDA:1day` or `NVDA`) into
 * `{ symbol, timeframe }`, or null when empty.
 */
export function parseChartDeepLinkParam(
  rawChart: string | null | undefined,
): { symbol: string; timeframe: string } | null {
  const cleaned = (rawChart ?? '').trim();
  if (!cleaned) return null;
  const colonIdx = cleaned.lastIndexOf(':');
  const symbol = (colonIdx > 0 ? cleaned.slice(0, colonIdx) : cleaned).trim();
  const timeframe = (colonIdx > 0 ? cleaned.slice(colonIdx + 1) : '1day').trim() || '1day';
  if (!symbol) return null;
  return { symbol, timeframe };
}

/**
 * Resolve `?chart=<chartId>&layer=<layerId>` deep links inside the finance
 * pack's chat provider. Callers gate mounting on active thread, workspace,
 * server pack offer, and tab opener.
 */
export function useChartDeepLinks({
  workspaceId,
  onOpenPackTab,
}: {
  workspaceId: string;
  onOpenPackTab: (target: PackTarget) => void;
}): void {
  const location = useLocation();
  const navigate = useNavigate();
  const consumedChartRef = useRef<string | null>(null);

  useEffect(() => {
    if (consumedChartRef.current === location.key) return;
    const params = new URLSearchParams(location.search);
    const parsed = parseChartDeepLinkParam(params.get('chart'));
    if (!parsed) return;
    const rawLayer = params.get('layer')?.trim() || '';

    consumedChartRef.current = location.key;
    if (rawLayer) {
      const key = chartKeyFor(workspaceId, parsed.symbol, parsed.timeframe);
      if (key) {
        requestShowLayers(key, [rawLayer]);
      }
    }
    onOpenPackTab({
      kind: 'pack',
      packKind: 'chart',
      ask: { symbol: parsed.symbol, timeframe: parsed.timeframe, workspaceId },
    });
    params.delete('chart');
    params.delete('layer');
    const nextSearch = params.toString();
    navigate(
      { pathname: location.pathname, search: nextSearch ? `?${nextSearch}` : '' },
      { replace: true, state: location.state },
    );
  }, [
    workspaceId,
    onOpenPackTab,
    location.key,
    location.search,
    location.pathname,
    location.state,
    navigate,
  ]);
}

/**
 * Renderless bridge mounted only when deep-link routing is active and ready, so
 * callers that mount `PackChatProviders` outside a Router (e.g. registry dumps)
 * never invoke `useLocation()` / `useNavigate()`.
 */
export function ChartDeepLinkBridge(props: {
  workspaceId: string;
  onOpenPackTab: (target: PackTarget) => void;
}): null {
  useChartDeepLinks(props);
  return null;
}
