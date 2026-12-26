/**
 * Read-only gating and desktop model lookup for the subagent panel (#1011).
 *
 * Verifies:
 * 1. Read-only `ChatTabBody` renders neither the send-now action nor the
 *    instruction button/input, while a writable tab shows both.
 * 2. Read-only `SubagentTranscript` (full-screen task route) withholds
 *    `onSendNow` while still rendering messages.
 * 3. `createTranscriptStore.toolCall` preserves `_subagentModel` via
 *    `resolveSubagentModel` for desktop DetailPanel tabs.
 */
import React from 'react';
import { act, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ZERO_USAGE } from '../../../utils/tokenUsage';
import ChatTabBody from '../../filePanel/ChatTabBody';
import { createChatSession } from '../../filePanel/chatSession';
import { createTranscriptStore } from '../../filePanel/transcriptStore';
import { SubagentTranscript } from '../../chatView/SubagentTranscript';
import type { AgentInfo, SubagentMessage } from '../../chatView/types';

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: null }),
}));

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'dark' }),
}));

vi.mock('@/hooks/useAllModels', () => ({
  useAllModels: () => ({
    allModels: [],
    seriesCatalog: [],
    customModels: [],
    metadata: {},
    rawApiResponse: null,
  }),
}));

const noRuns = async () => undefined;

function makeRunningAgent(): AgentInfo {
  const pendingInstruction: SubagentMessage = {
    id: 'sub-msg-1',
    role: 'user',
    content: 'Check Q3 filings first',
    contentType: 'text',
    timestamp: new Date('2026-08-01T00:00:00Z'),
    isStreaming: false,
    isPending: true,
    steerAccepted: true,
    inputId: 'in-1',
  };
  return {
    id: 'task:abc123',
    taskId: 'abc123',
    name: 'Task-abc123',
    description: 'Check filings',
    type: 'research',
    status: 'active',
    isActive: true,
    deferred: false,
    toolCalls: 0,
    tokenUsage: ZERO_USAGE,
    currentTool: '',
    messages: [pendingInstruction],
  };
}

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe('subagent panel read-only gating (#1011)', () => {
  it('hides send-now and instruction controls in ChatTabBody when readOnly is true, and shows them when writable', () => {
    const agent = makeRunningAgent();
    const session = createChatSession();
    const tab = { kind: 'chat' as const, id: 'tab-1', chatId: agent.id, title: 'Check filings', session };
    const sendInstruction = vi.fn().mockResolvedValue(undefined);
    const store = createTranscriptStore({
      messages: [],
      getAgent: (id) => (id === agent.id ? agent : undefined),
      chatActions: {
        threadId: 'thread-1',
        navigation: {},
        sendInstruction,
        readRuns: noRuns,
        readOnly: true,
        allowFiles: true,
      },
    });

    wrap(<ChatTabBody transcript={store.reader} tab={tab} />);

    expect(screen.getByText('Check Q3 filings first')).toBeTruthy();
    expect(screen.queryByTestId('send-now')).toBeNull();
    expect(screen.queryByRole('button', { name: /instruct/i })).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();

    act(() => {
      store.publish({
        messages: [],
        getAgent: (id) => (id === agent.id ? agent : undefined),
        chatActions: {
          threadId: 'thread-1',
          navigation: {},
          sendInstruction,
          readRuns: noRuns,
          readOnly: false,
          allowFiles: false,
        },
      });
    });

    expect(screen.getByTestId('send-now')).toBeTruthy();
    expect(screen.getByRole('button', { name: /instruct/i })).toBeTruthy();
  });

  it('hides send-now in full-screen SubagentTranscript when readOnly is true', () => {
    const agent = makeRunningAgent();
    const { rerender } = wrap(
      <SubagentTranscript
        agent={agent}
        threadId="thread-1"
        navigation={{}}
        live={true}
        readRuns={noRuns}
        readOnly={true}
        allowFiles={true}
      />,
    );

    expect(screen.getByText('Check Q3 filings first')).toBeTruthy();
    expect(screen.queryByTestId('send-now')).toBeNull();

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    rerender(
      <QueryClientProvider client={qc}>
        <SubagentTranscript
          agent={agent}
          threadId="thread-1"
          navigation={{}}
          live={true}
          readRuns={noRuns}
          readOnly={false}
          allowFiles={false}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByTestId('send-now')).toBeTruthy();
  });

  it('preserves _subagentModel on desktop DetailPanel lookups via transcriptStore.toolCall', () => {
    const actualModel = { id: 'gpt-5.4', provider: 'openai', displayName: 'GPT-5.4', effort: 'high' };
    const store = createTranscriptStore({
      messages: [
        {
          id: 'm-1',
          toolCallProcesses: {
            'call-task-1': {
              toolName: 'Task',
              toolCall: { args: {} },
              isComplete: true,
            },
          },
          subagentTasks: {
            'call-task-1': { status: 'completed' },
          },
        },
      ],
      resolveSubagentModel: (toolCallId) => (toolCallId === 'call-task-1' ? actualModel : undefined),
    });

    const record = store.reader.toolCall('call-task-1');
    expect(record?._subagentStatus).toBe('completed');
    expect(record?._subagentModel).toEqual(actualModel);
  });
});
