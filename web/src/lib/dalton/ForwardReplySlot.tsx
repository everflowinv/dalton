import React, { Suspense } from 'react';
import { withCopy } from '@/i18n';
import { runForTurn } from './turnRuns';

const ForwardReplyAction = React.lazy(
  withCopy(() => import('@/components/dalton/ForwardReplyAction'), ['dalton']),
);

export interface ForwardReplySlotProps {
  threadId: string | undefined;
  turnIndex: number | null;
  messageId: string;
  buttonClassName: string;
  iconClassName: string;
  iconStyle: React.CSSProperties;
  doneIcon: React.ReactNode;
}

export function ForwardReplySlot({
  threadId,
  turnIndex,
  messageId,
  buttonClassName,
  iconClassName,
  iconStyle,
  doneIcon,
}: ForwardReplySlotProps): React.ReactNode {
  if (
    !threadId ||
    turnIndex === null ||
    messageId !== `history-assistant-${turnIndex}` ||
    !runForTurn(threadId, turnIndex)
  ) {
    return null;
  }
  return (
    <Suspense fallback={null}>
      <ForwardReplyAction
        threadId={threadId}
        turnIndex={turnIndex}
        messageId={messageId}
        buttonClassName={buttonClassName}
        iconClassName={iconClassName}
        iconStyle={iconStyle}
        doneIcon={doneIcon}
      />
    </Suspense>
  );
}
