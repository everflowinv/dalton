import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';

const shell = vi.hoisted(() => ({ desktopSetAttention: vi.fn<(attention: { count: number; markAllRead?: string }) => void>() }));
vi.mock('@/lib/desktop', async (original) => ({
  ...(await original<typeof import('@/lib/desktop')>()),
  canNotify: () => true,
  desktopSetAttention: shell.desktopSetAttention,
}));
vi.mock('@/lib/desktopNotifications/ApprovalNotifier', () => ({ ApprovalNotifier: () => null }));
vi.mock('@/lib/desktopNotifications/VendorTermsNotifier', () => ({ VendorTermsNotifier: () => null }));

import { DesktopNotifier } from '@/lib/desktopNotifications/DesktopNotifier';
import { applyFeedEvent, applySnapshot, getThreadAttention, resetThreadLifecycle } from '@/lib/threadLifecycle/store';

const entry = (id: string, seq: number, over: object = {}) => ({
  thread_id: id, workspace_id: 'w', run_id: `r-${id}`, run_seq: seq,
  status: 'completed' as const, interrupt_reason: null, last_seen_run_seq: 0, ...over,
});

describe('app badge', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetThreadLifecycle();
    shell.desktopSetAttention.mockClear();
  });
  afterEach(() => { vi.useRealTimers(); });

  it('leaves out a scheduled task’s result, from a snapshot or live, and counts one waiting for input', () => {
    applySnapshot({
      as_of_seq: 10,
      oldest_included_unseen_seq: 0,
      live: [entry('asks', 4, { status: 'interrupted', origin: 'automation' })],
      unseen: [entry('mine', 1), entry('task', 2, { origin: 'automation' })],
    });
    renderWithProviders(<DesktopNotifier />);
    act(() => {
      const run = { thread_id: 'live-task', run_id: 'r-live', run_seq: 11 };
      applyFeedEvent({ ...run, type: 'run_started', status: 'running', origin: 'automation' });
      applyFeedEvent({ ...run, type: 'run_settled', status: 'completed' });
      vi.advanceTimersByTime(1000);
    });

    expect([...getThreadAttention().unseen].sort()).toEqual(['live-task', 'mine', 'task']);
    expect(shell.desktopSetAttention.mock.lastCall?.[0]).toMatchObject({ count: 2, markAllRead: expect.any(String) });
  });

  it('drops a result already counted once a snapshot names it a scheduled task’s', () => {
    renderWithProviders(<DesktopNotifier />);
    act(() => {
      applyFeedEvent({ type: 'run_settled', thread_id: 'late', run_id: 'r-late', run_seq: 50, status: 'completed' });
      vi.advanceTimersByTime(1000);
    });
    expect(shell.desktopSetAttention.mock.lastCall![0]).toMatchObject({ count: 1, threads: [{ id: 'late' }] });
    act(() => {
      applySnapshot({ as_of_seq: 50, oldest_included_unseen_seq: 50, live: [], unseen: [entry('late', 50, { origin: 'automation' })] });
      vi.advanceTimersByTime(1000);
    });
    expect(getThreadAttention().unseen.has('late')).toBe(true);
    expect(shell.desktopSetAttention.mock.lastCall![0]).toMatchObject({ count: 0, threads: [], markAllRead: expect.any(String) });
  });
});
