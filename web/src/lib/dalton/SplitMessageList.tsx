import React from 'react';
import type { ForkDividerEvent } from '@/types/api';
import { useBotChatMode } from '@/lib/transcriptDisplay';
import { useWorkspaceFolders } from '@/pages/ChatAgent/contexts/WorkspaceContext';
import { HandoffPlacesContext } from '@/pages/ChatAgent/components/analystHandoff/reportLinks';
import { CardColumn } from '@/pages/ChatAgent/components/charts/TermCard';
import { RunModelCatalog } from '@/pages/ChatAgent/components/messageList/RunModelLabel';
import { SharedThreadContext } from '@/pages/ChatAgent/components/messageList/SharedThreadContext';
import { ProseTyping, ProseTypingContext } from '@/pages/ChatAgent/components/messageList/proseTyping';
import { CollapseClock, CollapseClockContext } from '@/pages/ChatAgent/components/messageList/transcriptMotion';
import type { ShownPlan } from '@/pages/ChatAgent/components/messageList/requestPlans';
import type { MessageRecord } from '@/pages/ChatAgent/components/messageList/types';
import {
  PREFIX_STATIC_PROPS,
  SessionLoadingContext,
  useMessageListChunks,
  type MessageListSliceConfig,
} from './streamingListCache';

export type { MessageListSliceConfig };

export interface SplitMessageListBaseProps {
  messages: MessageRecord[];
  isLoading?: boolean;
  isLoadingHistory?: boolean;
  isSubagentView?: boolean;
  plans?: ReadonlyMap<string, ShownPlan>;
  holding?: boolean;
  awaitsComputer?: boolean;
  forkDivider?: ForkDividerEvent | null;
  openWork?: { turn: number } | null;
}

interface HeldTranscript {
  messages: MessageRecord[];
  plans?: ReadonlyMap<string, ShownPlan>;
  forkDivider?: ForkDividerEvent | null;
  holding?: boolean;
  awaitsComputer: boolean;
}

/**
 * Wraps the upstream `MessageListCore` component with append-only chunking so
 * settled history chunks keep stable keys and memoization across sends and
 * streamed chunks while keeping `MessageList.tsx` to a thin hook.
 */
export function createSplitMessageList<P extends SplitMessageListBaseProps>(
  Core: React.ComponentType<P & { _slice?: MessageListSliceConfig }>,
): React.ComponentType<P> {
  const MemoizedSlice = React.memo(Core) as React.ComponentType<P & { _slice?: MessageListSliceConfig }>;

  function SplitMessageList(props: P): React.ReactElement | null {
    const {
      messages: latest,
      isLoading,
      isLoadingHistory,
      isSubagentView,
      plans: latestPlans,
      holding: latestHolding,
      awaitsComputer: latestAwaits = false,
      forkDivider: latestForkDivider = null,
      openWork = null,
    } = props;

    // Preserve upstream history-load hold semantics so a mid-load replay never
    // flashes partial turns before loadConversationHistory's final commit.
    const [held, setHeld] = React.useState<HeldTranscript | null>(() => (isLoadingHistory ? { messages: [], awaitsComputer: false } : null));
    if (isLoadingHistory && held === null) setHeld({ messages: latest, plans: latestPlans, forkDivider: latestForkDivider, holding: latestHolding, awaitsComputer: latestAwaits });
    if (!isLoadingHistory && held !== null) setHeld(null);
    const messages = isLoadingHistory ? held?.messages ?? latest : latest;
    const plans = isLoadingHistory && held ? held.plans : latestPlans;
    const forkDivider = isLoadingHistory && held ? held.forkDivider ?? null : latestForkDivider;
    const holding = isLoadingHistory && held ? held.holding : latestHolding;
    const awaitsComputer = isLoadingHistory && held ? held.awaitsComputer : latestAwaits;

    const folders = useWorkspaceFolders();
    const { bot } = useBotChatMode();
    const sharedView = React.useContext(SharedThreadContext);
    const [typing] = React.useState(() => new ProseTyping());
    const [collapseClock] = React.useState(() => new CollapseClock());

    const enabled = !isSubagentView && !bot;
    const { chunks, loadingStore, places } = useMessageListChunks({
      messages,
      enabled,
      isLoading: !!isLoading,
      rootDir: folders?.rootDir,
      forkDivider,
      sharedView: sharedView ?? null,
      plans,
      typing,
      openWork,
    });

    if (!enabled || chunks.length === 0) {
      return <Core {...props} messages={messages} plans={plans} holding={holding} awaitsComputer={awaitsComputer} forkDivider={forkDivider} />;
    }

    return (
      <RunModelCatalog>
        <HandoffPlacesContext value={places}>
          <ProseTypingContext value={typing}>
            <CollapseClockContext value={collapseClock}>
              <CardColumn className="font-content md:sibling-space-y-6 sibling-space-y-4">
                {chunks.map((chunk, index) => {
                  const isLast = index === chunks.length - 1;
                  const firstId = chunk.messages[0]?.id;
                  const chunkKey = typeof firstId === 'string' && firstId ? firstId : chunk.start;
                  return (
                    <SessionLoadingContext key={chunkKey} value={chunk.settled ? loadingStore : null}>
                      <MemoizedSlice
                        {...props}
                        {...(chunk.settled ? PREFIX_STATIC_PROPS : {})}
                        messages={chunk.messages}
                        plans={chunk.settled ? chunk.plans : plans}
                        holding={isLast ? holding : false}
                        awaitsComputer={isLast ? awaitsComputer : false}
                        forkDivider={forkDivider}
                        _slice={chunk.slice}
                      />
                    </SessionLoadingContext>
                  );
                })}
              </CardColumn>
            </CollapseClockContext>
          </ProseTypingContext>
        </HandoffPlacesContext>
      </RunModelCatalog>
    );
  }

  SplitMessageList.displayName = 'MessageList';
  return SplitMessageList;
}
