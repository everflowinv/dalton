import { describe, expect, it } from 'vitest';
import { noteTurnRun, runForTurn } from '../turnRuns';

describe('turnRuns', () => {
  it('records a runId and overwrites the previous value for the same turn', () => {
    const threadId = 'turn-runs-overwrite';
    noteTurnRun(threadId, 2, 'run-old');
    expect(runForTurn(threadId, 2)).toBe('run-old');

    noteTurnRun(threadId, 2, 'run-new');
    expect(runForTurn(threadId, 2)).toBe('run-new');
    noteTurnRun(threadId, 2, undefined);
  });

  it('deletes the record when runId is undefined', () => {
    const threadId = 'turn-runs-delete';
    noteTurnRun(threadId, 0, 'run-0');
    noteTurnRun(threadId, 1, 'run-1');

    noteTurnRun(threadId, 0, undefined);

    expect(runForTurn(threadId, 0)).toBeNull();
    expect(runForTurn(threadId, 1)).toBe('run-1');
    noteTurnRun(threadId, 1, undefined);
  });

  it('keeps threads isolated and returns null for missing inputs', () => {
    const threadA = 'turn-runs-iso-a';
    const threadB = 'turn-runs-iso-b';
    noteTurnRun(threadA, 0, 'run-a');
    noteTurnRun(threadB, 0, 'run-b');

    expect(runForTurn(threadA, 0)).toBe('run-a');
    expect(runForTurn(threadB, 0)).toBe('run-b');
    expect(runForTurn('turn-runs-missing', 0)).toBeNull();
    expect(runForTurn(null, 0)).toBeNull();
    expect(runForTurn(threadA, null)).toBeNull();

    noteTurnRun(threadA, 0, undefined);
    noteTurnRun(threadB, 0, undefined);
  });
});
