import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import { api } from '@/api/client';
import { applySnapshot, getThreadAttention, type SnapshotFrame } from '@/lib/threadLifecycle/store';
import { MarkAllReadButton } from '../MarkAllReadButton';

function snapshot(unseen: Record<string, number>, asOf = 100): SnapshotFrame {
  return {
    v: 1,
    as_of_seq: asOf,
    oldest_included_unseen_seq: 0,
    live: [],
    unseen: Object.entries(unseen).map(([id, seq]) => ({
      thread_id: id, workspace_id: 'w', run_id: `r-${seq}`, run_seq: seq,
      status: 'completed', interrupt_reason: null, last_seen_run_seq: 0,
    })),
  } as SnapshotFrame;
}

describe('MarkAllReadButton', () => {
  afterEach(() => vi.restoreAllMocks());

  it('clears what was unread when pressed, and leaves a run that finished meanwhile', async () => {
    const post = vi.spyOn(api, 'post').mockImplementation(async () => {
      applySnapshot(snapshot({ a: 5, b: 7 }, 101));
      return { data: { marked: 2 }, status: 200, statusText: 'OK', headers: {} };
    });
    act(() => applySnapshot(snapshot({ a: 5, b: 6 })));
    renderWithProviders(<MarkAllReadButton label="Mark all read" />);

    fireEvent.click(screen.getByRole('button', { name: 'Mark all read' }));
    await waitFor(() => expect([...getThreadAttention().unseen]).toEqual(['b']));
    expect(post).toHaveBeenCalledWith('/api/v1/dalton/threads/seen-all');
  });

  it('keeps the threads unread when the call fails, and is not drawn with nothing unread', async () => {
    vi.spyOn(api, 'post').mockRejectedValue(new Error('offline'));
    act(() => applySnapshot(snapshot({ c: 201 }, 300)));
    renderWithProviders(<MarkAllReadButton label="Mark all read" />);
    const button = screen.getByRole('button', { name: 'Mark all read' });
    fireEvent.click(button);
    await waitFor(() => expect(button).toBeEnabled());
    expect(getThreadAttention().unseen.has('c')).toBe(true);

    act(() => applySnapshot(snapshot({}, 400)));
    expect(screen.queryByRole('button')).toBeNull();
  });
});
