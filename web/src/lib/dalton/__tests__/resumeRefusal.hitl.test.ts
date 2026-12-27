import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { Mock } from 'vitest';
import { act, waitFor } from '@testing-library/react';
import { renderHookWithProviders } from '@/test/utils';
import enChatView from '@/locales/chatView/en-US.json';
import { settleMountEffect } from '@/pages/ChatAgent/hooks/__tests__/chatHookHarness';

const EN_STRINGS: Record<string, string> = {
  'chatView:chat.resumeVerificationUnavailable': enChatView.chat.resumeVerificationUnavailable,
  'chatView:chat.resumeFailedRetry': enChatView.chat.resumeFailedRetry,
};

vi.mock('react-i18next', () => {
  const t = (key: string) => EN_STRINGS[key] ?? key;
  return { useTranslation: () => ({ t }) };
});

vi.mock('@/lib/supabase', () => ({ supabase: null }));

vi.mock('@/pages/ChatAgent/hooks/utils/threadStorage', () => ({
  getStoredThreadId: vi.fn().mockReturnValue(null),
  setStoredThreadId: vi.fn(),
  removeStoredThreadId: vi.fn(),
}));

vi.mock('@/pages/ChatAgent/utils/api', async () =>
  (await import('@/pages/ChatAgent/hooks/__tests__/chatHookHarness')).apiMockModule());

import {
  getHandoffLiveness,
  getWorkflowStatus,
  reconnectToWorkflowStream,
  replayThreadHistory,
  sendChatMessageStream,
  sendHitlResponse,
} from '@/pages/ChatAgent/utils/api';
import { useChatMessages } from '@/pages/ChatAgent/hooks/useChatMessages';
import { projectTurns } from '@/pages/ChatAgent/components/messageList/turnProjection';

const mockSendStream = sendChatMessageStream as Mock;
const mockSendHitl = vi.mocked(sendHitlResponse);
const mockGetWorkflowStatus = getWorkflowStatus as Mock;
const mockGetHandoffLiveness = vi.mocked(getHandoffLiveness);
const mockReconnectStream = reconnectToWorkflowStream as Mock;
const mockReplayHistory = replayThreadHistory as Mock;

const questionInterrupt = {
  event: 'interrupt',
  interrupt_id: 'int-ask',
  action_requests: [{ type: 'ask_user_question', question: 'Proceed?', options: [], allow_multiple: false }],
};

describe('HITL resume 503 resume_verification_unavailable', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetWorkflowStatus.mockResolvedValue({ can_reconnect: false, status: 'completed' });
    mockGetHandoffLiveness.mockResolvedValue({ liveness: [], runs: [], steers: [] });
    mockReconnectStream.mockResolvedValue({ disconnected: false, aborted: false, contentLocation: null });
    mockReplayHistory.mockResolvedValue(undefined);
    mockSendStream.mockImplementation(async (...args: unknown[]) => {
      const opts = args[3] as { onEvent: (e: Record<string, unknown>) => void };
      opts.onEvent({ event: 'metadata', thread_id: 'thread-1', run_id: 'run-0', turn_index: 0 });
      opts.onEvent(questionInterrupt);
      return { disconnected: false };
    });
  });

  it('shows English text, keeps Retry available, and omits plan links on English UI', async () => {
    const serverChinese = '暂时无法校验该回合的模型配置，请稍后重试。';
    mockSendHitl.mockRejectedValueOnce(
      Object.assign(new Error(serverChinese), {
        status: 503,
        errorInfo: {
          type: 'resume_verification_unavailable',
          code: 'resume_verification_unavailable',
          message: serverChinese,
        },
      }),
    );

    const { result } = renderHookWithProviders(() =>
      useChatMessages('ws-test', 'thread-1', { onFileArtifact: vi.fn() }),
    );
    await settleMountEffect();

    await act(async () => {
      await result.current.handleSendMessage('Run check');
    });
    await waitFor(() => expect(result.current.pendingInterrupt).not.toBeNull());

    await act(async () => {
      result.current.handleAnswerQuestion('Yes', 'int-ask', 'int-ask');
    });

    await waitFor(() => expect(mockSendHitl).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.messageError).toBe(enChatView.chat.resumeVerificationUnavailable);
    expect(typeof result.current.messageError).toBe('string');
    expect(String(result.current.messageError)).not.toMatch(/[\u4e00-\u9fff]/);
    expect(result.current.pendingInterrupt).not.toBeNull();

    const failedBubble = result.current.messages.filter((m) => m.role === 'assistant').at(-1);
    expect(failedBubble?.error).toBe(true);
    expect(failedBubble?.unadmitted).toBe(true);
    expect(failedBubble?.structuredError).toEqual({ message: enChatView.chat.resumeFailedRetry });

    // Retry from the preserved interrupt card succeeds with a real turn_index and no duplicate turn numbers.
    mockSendHitl.mockImplementationOnce(async (_hitl, _ws, _tid, opts = {}) => {
      opts.onEvent?.({ event: 'metadata', thread_id: 'thread-1', run_id: 'run-ok', turn_index: 1 });
      opts.onEvent?.({ event: 'message_chunk', content: 'done', content_type: 'text', finish_reason: 'stop' });
      return { disconnected: false, aborted: false, contentLocation: null };
    });
    await act(async () => {
      result.current.handleAnswerQuestion('Yes', 'int-ask', 'int-ask');
    });
    await waitFor(() => expect(mockSendHitl).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.pendingInterrupt).toBeNull();

    const projected = projectTurns(result.current.messages);
    const assistantTurns = projected
      .filter((entry) => entry.message.role === 'assistant' && entry.turnIndex !== null)
      .map((entry) => entry.turnIndex);
    expect(assistantTurns).toEqual([0, 1]);
    expect(new Set(assistantTurns).size).toBe(assistantTurns.length);
  });

  it('keeps non-Dalton 503 errors on the quota/service-unavailable path without marking the bubble failed', async () => {
    mockSendHitl.mockRejectedValueOnce(
      Object.assign(new Error('Quota service offline'), {
        status: 503,
        errorInfo: { message: 'Quota service offline' },
      }),
    );

    const { result } = renderHookWithProviders(() =>
      useChatMessages('ws-test', 'thread-1', { onFileArtifact: vi.fn() }),
    );
    await settleMountEffect();

    await act(async () => {
      await result.current.handleSendMessage('Run check');
    });
    await waitFor(() => expect(result.current.pendingInterrupt).not.toBeNull());

    await act(async () => {
      result.current.handleAnswerQuestion('Yes', 'int-ask', 'int-ask');
    });

    await waitFor(() => expect(mockSendHitl).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.messageError).toEqual(
      expect.objectContaining({ message: 'Quota service offline' }),
    );
    const settledBubble = result.current.messages.filter((m) => m.role === 'assistant').at(-1);
    expect(settledBubble?.error).not.toBe(true);
  });
});
