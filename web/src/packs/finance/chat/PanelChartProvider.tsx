import { useEffect } from 'react';
import { ChartComposerContext } from '@/components/chart/chartComposer';
import type { ChatViewProviderProps } from '@/packs/slots/chatView';
import { usePanelChart } from './usePanelChart';
import { ChartDeepLinkBridge } from '../dalton/useChartDeepLinks'; // DALTON-HOOK(channel-deep-links)

/**
 * The thread's chart composer around its chat view: every send carries what
 * the charts in its panel show (`chart_views`), so the agent's snapshot
 * paints the same view.
 */
export function PanelChartProvider({ composer: chatInputRef, sendContext, active, workspaceId, offered, onOpenPackTab, children }: ChatViewProviderProps) {
  const { composer } = usePanelChart(chatInputRef);
  useEffect(() => sendContext.register(() => {
    const views = composer.collectViews();
    return views.length > 0 ? { chart_views: views } : {};
  }), [sendContext, composer]);
  return (
    <ChartComposerContext value={composer}>
      {active && workspaceId && offered && onOpenPackTab && <ChartDeepLinkBridge workspaceId={workspaceId} onOpenPackTab={onOpenPackTab} /> /* DALTON-HOOK(channel-deep-links) */}
      {children}
    </ChartComposerContext>
  );
}
