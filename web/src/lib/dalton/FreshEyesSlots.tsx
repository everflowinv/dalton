import React, { Suspense, useState } from 'react';
import { ScanEye } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { TurnModel } from '@/types/chat';
import { useMessageActions } from '@/pages/ChatAgent/components/messageList/MessageActionsContext';
import { useFreshEyesForResponse, useFreshEyesThreadState } from './freshEyesStore';
import { replyRunIdForAction } from './turnRuns';

const FreshEyesAction = React.lazy(() => import('@/components/dalton/FreshEyesAction'));
const FreshEyesCards = React.lazy(() => import('@/components/dalton/FreshEyesCards'));

export interface FreshEyesActionSlotProps {
  threadId: string | undefined;
  turnIndex: number | null;
  messageRunId?: string | null;
  turnModel?: TurnModel;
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
}

/**
 * Lightweight entry button placed beside thumbs up/down on completed assistant replies.
 * Defers loading the popover form and model picker until first click; outer pages
 * already load the `dalton` copy namespace.
 */
export function FreshEyesActionSlot({
  threadId,
  turnIndex,
  messageRunId,
  turnModel,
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
}: FreshEyesActionSlotProps): React.ReactNode {
  const { t } = useTranslation();
  const [activated, setActivated] = useState(false);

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

  const label = t('dalton:freshEyes.trigger');
  const hint = t('dalton:freshEyes.triggerHint');

  const lightButton = (
    <button
      type="button"
      data-testid="fresh-eyes-trigger"
      className={buttonClassName}
      title={hint}
      aria-label={label}
      onClick={() => setActivated(true)}
    >
      <ScanEye className={iconClassName} style={iconStyle} aria-hidden />
    </button>
  );

  if (!activated) {
    return lightButton;
  }

  return (
    <Suspense fallback={lightButton}>
      <FreshEyesAction
        threadId={threadId}
        turnIndex={turnIndex}
        responseId={responseId}
        turnModel={turnModel}
        defaultOpen
        buttonClassName={buttonClassName}
        iconClassName={iconClassName}
        iconStyle={iconStyle}
      />
    </Suspense>
  );
}

export interface FreshEyesCardsSlotProps {
  threadId: string | undefined;
  turnIndex: number;
  messageRunId?: string | null;
  mainTurnLive?: boolean;
  readOnly?: boolean;
}

/**
 * Lazy cards container placed right under a turn's tail assistant bubble.
 * Reads strictly from the thread's single `FreshEyesProvider` by `responseId`;
 * downloads no card chunk when this reply has no independent answers.
 */
export function FreshEyesCardsSlot({
  threadId,
  turnIndex,
  messageRunId,
  mainTurnLive = false,
  readOnly = false,
}: FreshEyesCardsSlotProps): React.ReactNode {
  const { widgetPrompts } = useMessageActions();
  const { accessDenied } = useFreshEyesThreadState();
  const responseId = replyRunIdForAction({
    threadId,
    turnIndex,
    messageRunId,
    turnLive: false,
    hasBody: true,
    isAssistant: true,
    isTurnTail: true,
  });
  const records = useFreshEyesForResponse(accessDenied ? null : responseId);
  if (!threadId || accessDenied || records.length === 0) return null;

  return (
    <Suspense fallback={null}>
      <FreshEyesCards
        records={records}
        threadId={threadId}
        turnIndex={turnIndex}
        mainTurnLive={mainTurnLive}
        readOnly={readOnly}
        onCompare={widgetPrompts?.sendPrompt ? (text) => widgetPrompts.sendPrompt!(text) : undefined}
      />
    </Suspense>
  );
}
