// @vitest-environment node
import { describe, expect, it, vi } from 'vitest';
import { discardedToolResultMeta } from '@/lib/dalton/streamDiscard';
import { handleSubagentToolCallResult } from '@/pages/ChatAgent/session/subagents/liveEventHandlers';
import type { StreamRefs, UpdateSubagentCard } from '@/pages/ChatAgent/session/streamRefs';

describe('discardedToolResultMeta integration in handleSubagentToolCallResult', () => {
  it('propagates status, discarded=true, and discarded_reason verbatim and omits others', () => {
    expect(discardedToolResultMeta({})).toEqual({});
    expect(discardedToolResultMeta({ discarded: false, status: '', discarded_reason: '' })).toEqual({});
    expect(
      discardedToolResultMeta({ status: 'error', discarded: true, discarded_reason: 'output_cap' }),
    ).toEqual({
      status: 'error',
      discarded: true,
      discarded_reason: 'output_cap',
    });

    const refs: StreamRefs = {
      contentOrderCounterRef: { current: 1 },
      currentReasoningIdRef: { current: null },
      currentToolCallIdRef: { current: null },
      subagentStateRefs: {
        'task-1': {
          contentOrderCounterRef: { current: 1 },
          currentReasoningIdRef: { current: null },
          currentToolCallIdRef: { current: null },
          runIndex: 0,
          messages: [
            {
              id: 'a-1',
              toolCallProcesses: {
                'tc-1': { toolName: 'WriteFile', isInProgress: true, isComplete: false },
              },
              contentSegments: [{ type: 'tool_call', toolCallId: 'tc-1', order: 1 }],
            },
          ],
        },
      },
    };
    const updateSubagentCard = vi.fn<UpdateSubagentCard>();

    handleSubagentToolCallResult({
      taskId: 'task-1',
      assistantMessageId: 'a-1',
      toolCallId: 'tc-1',
      result: {
        content: 'discarded',
        content_type: 'text',
        tool_call_id: 'tc-1',
        status: 'error',
        discarded: true,
        discarded_reason: 'malformed_call',
      },
      refs,
      updateSubagentCard,
    });

    expect(updateSubagentCard).toHaveBeenCalledTimes(1);
    const patch = updateSubagentCard.mock.calls[0][1] as {
      messages: Array<{ toolCallProcesses: Record<string, { toolCallResult: unknown }> }>;
    };
    expect(patch.messages[0].toolCallProcesses['tc-1'].toolCallResult).toEqual({
      content: 'discarded',
      content_type: 'text',
      tool_call_id: 'tc-1',
      artifact: undefined,
      status: 'error',
      discarded: true,
      discarded_reason: 'malformed_call',
    });
  });
});
