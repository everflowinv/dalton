import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { useWorkspaceSharingEntry } from '../workspaceSharingEntry';

const h = vi.hoisted(() => ({
  status: 'ready' as 'loading' | 'ready' | 'error',
  isConfirming: false,
  isInternal: true,
  caps: new Set<string>(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    status: h.status,
    isConfirming: h.isConfirming,
    isInternal: h.isInternal,
  }),
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    hasCapability: (cap: string | string[]) =>
      Array.isArray(cap) ? cap.some((c) => h.caps.has(c)) : h.caps.has(cap),
  }),
}));

describe('useWorkspaceSharingEntry', () => {
  beforeEach(() => {
    h.status = 'ready';
    h.isConfirming = false;
    h.isInternal = true;
    h.caps = new Set();
  });

  it('returns true for internal member with colleague_sharing or conversation_archive', () => {
    h.caps = new Set(['colleague_sharing']);
    const { result, rerender } = renderHook(() => useWorkspaceSharingEntry());
    expect(result.current).toBe(true);

    h.caps = new Set(['conversation_archive']);
    rerender();
    expect(result.current).toBe(true);
  });

  it('returns false for external member even with both capabilities', () => {
    h.isInternal = false;
    h.caps = new Set(['colleague_sharing', 'conversation_archive']);
    const { result } = renderHook(() => useWorkspaceSharingEntry());
    expect(result.current).toBe(false);
  });

  it('returns false while caller identity is confirming/unconfirmed', () => {
    // useCallerIdentity yields isInternal=false while initial status is loading/error.
    h.status = 'loading';
    h.isConfirming = true;
    h.isInternal = false;
    h.caps = new Set(['colleague_sharing']);
    const { result } = renderHook(() => useWorkspaceSharingEntry());
    expect(result.current).toBe(false);
  });

  it('returns false for internal member when neither sharing capability is enabled', () => {
    h.isInternal = true;
    h.caps = new Set();
    const { result } = renderHook(() => useWorkspaceSharingEntry());
    expect(result.current).toBe(false);
  });
});
