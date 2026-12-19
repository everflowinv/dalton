import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHookWithProviders as renderHook } from '@/test/utils';
import type { ArtifactVersionView } from '@/pages/ChatAgent/components/filePanel/useArtifactVersionView';
import {
  toLiveOnlyVersionView,
  useCanCommentInOwnWorkspace,
} from '../useCanCommentInOwnWorkspace';

const state = vi.hoisted(() => ({
  artifactCommentsEnabled: true,
  canActAsOwner: true,
  isExternal: false,
  isConfirming: false,
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      ...actual.useCapabilities(),
      artifactCommentsEnabled: state.artifactCommentsEnabled,
    }),
  };
});

vi.mock('@/hooks/useCallerIdentity', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCallerIdentity')>();
  return {
    ...actual,
    useCallerIdentity: () => ({
      ...actual.useCallerIdentity(),
      tier: state.isExternal ? 'external' : state.canActAsOwner ? 'internal' : 'unknown',
      status: state.isConfirming ? 'loading' : 'ready',
      canActAsOwner: state.canActAsOwner,
      isExternal: state.isExternal,
      isConfirming: state.isConfirming,
    }),
  };
});

describe('useCanCommentInOwnWorkspace', () => {
  beforeEach(() => {
    state.artifactCommentsEnabled = true;
    state.canActAsOwner = true;
    state.isExternal = false;
    state.isConfirming = false;
  });

  it('allows internal/admin members in their own workspace', () => {
    const { result } = renderHook(() => useCanCommentInOwnWorkspace());
    expect(result.current).toBe(true);
  });

  it('allows external members in their own workspace', () => {
    state.canActAsOwner = false;
    state.isExternal = true;
    const { result } = renderHook(() => useCanCommentInOwnWorkspace());
    expect(result.current).toBe(true);
  });

  it('blocks external and internal members in colleague/shared workspaces', () => {
    state.canActAsOwner = false;
    state.isExternal = true;
    const extColleague = renderHook(() => useCanCommentInOwnWorkspace({ isColleague: true }));
    expect(extColleague.result.current).toBe(false);

    state.canActAsOwner = true;
    state.isExternal = false;
    const intColleague = renderHook(() => useCanCommentInOwnWorkspace({ isColleague: true }));
    expect(intColleague.result.current).toBe(false);
  });

  it('blocks unknown, confirming, or read-only surfaces', () => {
    state.canActAsOwner = false;
    state.isExternal = false;
    expect(renderHook(() => useCanCommentInOwnWorkspace()).result.current).toBe(false);

    state.canActAsOwner = true;
    state.isConfirming = true;
    expect(renderHook(() => useCanCommentInOwnWorkspace()).result.current).toBe(false);

    state.isConfirming = false;
    expect(renderHook(() => useCanCommentInOwnWorkspace({ readOnly: true })).result.current).toBe(
      false,
    );
  });

  it('respects requireCommentsSwitch only when requested', () => {
    state.artifactCommentsEnabled = false;
    expect(
      renderHook(() => useCanCommentInOwnWorkspace({ requireCommentsSwitch: true })).result.current,
    ).toBe(false);
    expect(
      renderHook(() => useCanCommentInOwnWorkspace({ requireCommentsSwitch: false })).result.current,
    ).toBe(true);
  });

  it('uses explicit callerTier when provided', () => {
    state.canActAsOwner = false;
    state.isExternal = false;
    state.isConfirming = true;
    expect(renderHook(() => useCanCommentInOwnWorkspace({ callerTier: 'external' })).result.current).toBe(
      true,
    );
    expect(renderHook(() => useCanCommentInOwnWorkspace({ callerTier: 'internal' })).result.current).toBe(
      true,
    );
    expect(renderHook(() => useCanCommentInOwnWorkspace({ callerTier: 'unknown' })).result.current).toBe(
      false,
    );
    expect(
      renderHook(() =>
        useCanCommentInOwnWorkspace({ callerTier: 'external', isColleague: true }),
      ).result.current,
    ).toBe(false);
  });
});

describe('toLiveOnlyVersionView', () => {
  const versioned: ArtifactVersionView = {
    record: undefined,
    versions: undefined,
    version: 2,
    entry: { seq: 2, entry_path: 'report.html' } as ArtifactVersionView['entry'],
    missing: true,
    failed: true,
    retry: vi.fn(),
    updatedTo: 2,
    pick: vi.fn(),
  };

  it('keeps versioned view when versions are allowed', () => {
    expect(toLiveOnlyVersionView(versioned, true)).toBe(versioned);
  });

  it('forces live-only view when versions are disallowed', () => {
    const live = toLiveOnlyVersionView(versioned, false);
    expect(live.version).toBeNull();
    expect(live.entry).toBeNull();
    expect(live.missing).toBe(false);
    expect(live.failed).toBe(false);
    expect(live.updatedTo).toBeNull();
  });
});
