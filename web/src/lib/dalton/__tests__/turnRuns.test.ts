import { describe, expect, it } from 'vitest';
import { continuedRunId, replyRunIdForAction, withContinuedRunId } from '../turnRuns';

describe('turnRuns', () => {
  it('continuedRunId and withContinuedRunId copy runId directly from the referenced assistant bubble', () => {
    const messages = [
      { id: 'user-0', role: 'user', content: 'Hi' },
      { id: 'history-assistant-0', role: 'assistant', runId: 'run-0' },
      { id: 'history-assistant-1', role: 'assistant' },
    ];

    expect(continuedRunId(messages, 'history-assistant-0')).toBe('run-0');
    expect(continuedRunId(messages, 'history-assistant-1')).toBeUndefined();
    expect(continuedRunId(messages, 'user-0')).toBeUndefined();
    expect(continuedRunId(messages, 'missing')).toBeUndefined();
    expect(continuedRunId(messages, null)).toBeUndefined();

    expect(
      withContinuedRunId(messages, 'history-assistant-0', { id: 'history-assistant-steering-0-1', isSteering: true }),
    ).toEqual({
      id: 'history-assistant-steering-0-1',
      isSteering: true,
      runId: 'run-0',
    });

    const plain = { id: 'history-assistant-steering-1-1', isSteering: true };
    expect(withContinuedRunId(messages, 'history-assistant-1', plain)).toBe(plain);
  });

  it('replyRunIdForAction reads strictly the bubble row runId with no message-id or thread-map fallback', () => {
    const threadId = 'turn-runs-gate';

    // Any assistant bubble carrying runId is actionable when not gated out
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'run-replayed-1' })).toBe('run-replayed-1');
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'run-live-new' })).toBe('run-live-new');
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'run-regen-new' })).toBe('run-regen-new');

    // Missing runId never falls back
    expect(replyRunIdForAction({ threadId, turnIndex: 1 })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: null })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: '' })).toBeNull();

    // Stopped or errored WITH body is actionable; with NO body is not
    expect(
      replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'run-stop', isStopped: true, hasBody: true }),
    ).toBe('run-stop');
    expect(
      replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'run-stop', isStopped: true, hasBody: false }),
    ).toBeNull();
    expect(
      replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', hasError: true, hasBody: false }),
    ).toBeNull();
    expect(
      replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', hasError: true, hasBody: true }),
    ).toBe('r');

    // Blocked states
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', isAssistant: false })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', turnLive: true })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', isSteering: true })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', isTurnTail: false })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', isSubagentView: true })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', borrowedFrom: 'origin' })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', readOnly: true })).toBeNull();
    expect(replyRunIdForAction({ threadId, turnIndex: 1, messageRunId: 'r', unloaded: true })).toBeNull();
  });
});
