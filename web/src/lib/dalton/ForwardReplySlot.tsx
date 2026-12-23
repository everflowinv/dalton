import React, { Suspense } from 'react';
import { withCopy } from '@/i18n';
import { replyRunIdForAction } from './turnRuns';

const ForwardReplyAction = React.lazy(
  withCopy(() => import('@/components/dalton/ForwardReplyAction'), ['dalton']),
);

export interface ForwardReplySlotProps {
  threadId: string | undefined;
  turnIndex: number | null;
  messageRunId?: string | null;
  isAssistant?: boolean;
  isTurnTail?: boolean;
  turnLive?: boolean;
  readOnly?: boolean;
  isSubagentView?: boolean;
  borrowedFrom?: string | null;
  hasError?: boolean;
  hasBody?: boolean;
  unloaded?: boolean;
  isSteering?: boolean;
  isStopped?: boolean;
  buttonClassName: string;
  iconClassName: string;
  iconStyle: React.CSSProperties;
  doneIcon: React.ReactNode;
}

export function ForwardReplySlot({
  threadId,
  turnIndex,
  messageRunId,
  isAssistant = true,
  isTurnTail = true,
  turnLive = false,
  readOnly = false,
  isSubagentView = false,
  borrowedFrom = null,
  hasError = false,
  hasBody = true,
  unloaded = false,
  isSteering = false,
  isStopped = false,
  buttonClassName,
  iconClassName,
  iconStyle,
  doneIcon,
}: ForwardReplySlotProps): React.ReactNode {
  const responseId = replyRunIdForAction({
    threadId,
    turnIndex,
    messageRunId,
    isAssistant,
    isTurnTail,
    turnLive,
    readOnly,
    isSubagentView,
    borrowedFrom,
    hasError,
    hasBody,
    unloaded,
    isSteering,
    isStopped,
  });
  if (!responseId || !threadId || turnIndex === null) {
    return null;
  }
  return (
    <Suspense fallback={null}>
      <ForwardReplyAction
        threadId={threadId}
        responseId={responseId}
        buttonClassName={buttonClassName}
        iconClassName={iconClassName}
        iconStyle={iconStyle}
        doneIcon={doneIcon}
      />
    </Suspense>
  );
}
