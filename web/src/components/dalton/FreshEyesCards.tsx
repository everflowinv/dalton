import React from 'react';
import type { FreshEyesRecord } from '@/lib/dalton/freshEyesApi';
import { FreshEyesCard } from './FreshEyesCard';

export interface FreshEyesCardsProps {
  records: FreshEyesRecord[];
  threadId: string;
  turnIndex: number;
  mainTurnLive?: boolean;
  readOnly?: boolean;
  onCompare?: (text: string) => void;
}

export function FreshEyesCards({
  records,
  threadId,
  turnIndex,
  mainTurnLive = false,
  readOnly = false,
  onCompare,
}: FreshEyesCardsProps): React.ReactElement | null {
  if (records.length === 0) return null;
  return (
    <div data-testid="fresh-eyes-cards" className="mt-2.5 flex flex-col gap-2.5">
      {records.map((record, i) => (
        <FreshEyesCard
          key={record.fresh_eyes_id}
          record={record}
          index={i + 1}
          threadId={threadId}
          turnIndex={turnIndex}
          mainTurnLive={mainTurnLive}
          readOnly={readOnly}
          onCompare={onCompare}
        />
      ))}
    </div>
  );
}

export default FreshEyesCards;
