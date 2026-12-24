import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import type { ColleagueWorkspaceState } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { existingArtifactLookupWorkspaceId, useDaltonPanelAccess } from '../panelAccess';

const mocks = vi.hoisted(() => ({
  colleague: {
    isColleague: false,
    isUnavailable: false,
    isPending: false,
    accessLost: false,
    canComment: true,
    ownerName: null,
    ownerEmail: null,
  } as ColleagueWorkspaceState,
  source: null as ColleagueWorkspaceState | null,
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    isPlatform: false,
    status: 'ready',
    isConfirming: false,
    tier: 'admin',
  }),
}));
vi.mock('@/pages/ChatAgent/components/dalton/TeamSharing', () => ({
  useColleagueWorkspace: (id: string | null) => (id === 'ws-source' ? mocks.source ?? { ...mocks.colleague, isPending: false } : mocks.colleague),
}));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.source = null;
  mocks.colleague = {
    isColleague: false,
    isUnavailable: false,
    isPending: false,
    accessLost: false,
    canComment: true,
    ownerName: null,
    ownerEmail: null,
  };
});

describe('useDaltonPanelAccess — sibling workspace ownership states', () => {
  it('returns pending=true while target ownership query is still in flight', () => {
    mocks.colleague = {
      isColleague: false,
      isUnavailable: true,
      isPending: true,
      accessLost: false,
      canComment: false,
      ownerName: null,
      ownerEmail: null,
    };
    const { result } = renderHook(() =>
      useDaltonPanelAccess({
        showsSibling: true,
        workspaceId: 'ws-source',
        override: 'ws-loading',
        readOnly: false,
        isColleague: false,
        callerTier: 'admin',
      }),
    );
    expect(result.current).toEqual({
      readOnly: true,
      teamReadOnly: false,
      singleFileMode: true,
      callerTier: 'admin',
      pending: true,
    });
  });

  it('waits for the source workspace too on a cold deep link', () => {
    mocks.source = { ...mocks.colleague, isUnavailable: true, isPending: true };
    const { result } = renderHook(() =>
      useDaltonPanelAccess({
        showsSibling: true,
        workspaceId: 'ws-source',
        override: 'ws-own-sibling',
        readOnly: true,
        isColleague: false,
        callerTier: 'admin',
      }),
    );
    expect(result.current.pending).toBe(true);
  });

  it('grants full capability when target is confirmed owned and writable', () => {
    mocks.colleague = {
      isColleague: false,
      isUnavailable: false,
      isPending: false,
      accessLost: false,
      canComment: true,
      ownerName: null,
      ownerEmail: null,
    };
    const { result } = renderHook(() =>
      useDaltonPanelAccess({
        showsSibling: true,
        workspaceId: 'ws-source',
        override: 'ws-own-sibling',
        readOnly: false,
        isColleague: false,
        callerTier: 'admin',
      }),
    );
    expect(result.current).toEqual({
      readOnly: false,
      teamReadOnly: false,
      singleFileMode: false,
      callerTier: 'admin',
      pending: false,
    });
  });

  it('restricts a colleague sibling workspace even when can_write is true', () => {
    mocks.colleague = {
      isColleague: true,
      isUnavailable: false,
      isPending: false,
      accessLost: false,
      canComment: true,
      ownerName: 'Colleague',
      ownerEmail: null,
    };
    const { result } = renderHook(() =>
      useDaltonPanelAccess({
        showsSibling: true,
        workspaceId: 'ws-source',
        override: 'ws-colleague',
        readOnly: false,
        isColleague: false,
        callerTier: 'admin',
      }),
    );
    expect(result.current).toEqual({
      readOnly: true,
      teamReadOnly: true,
      singleFileMode: true,
      callerTier: 'admin',
      pending: false,
    });
  });

  it('restricts when target ownership query fails (settled unavailable)', () => {
    mocks.colleague = {
      isColleague: false,
      isUnavailable: true,
      isPending: false,
      accessLost: false,
      canComment: false,
      ownerName: null,
      ownerEmail: null,
    };
    const { result } = renderHook(() =>
      useDaltonPanelAccess({
        showsSibling: true,
        workspaceId: 'ws-source',
        override: 'ws-failed',
        readOnly: false,
        isColleague: false,
        callerTier: 'admin',
      }),
    );
    expect(result.current).toEqual({
      readOnly: true,
      teamReadOnly: true,
      singleFileMode: true,
      callerTier: 'admin',
      pending: false,
    });
  });
});

describe('existingArtifactLookupWorkspaceId', () => {
  it('returns workspaceId only for non-mirror readOnly panels', () => {
    expect(existingArtifactLookupWorkspaceId('ws-1', { kind: 'readOnly' })).toBe('ws-1');
    expect(existingArtifactLookupWorkspaceId('ws-1', { kind: 'readOnly', mirror: true })).toBeNull();
    expect(existingArtifactLookupWorkspaceId('ws-1', { kind: 'owner' })).toBeNull();
    expect(existingArtifactLookupWorkspaceId('ws-1', { kind: 'share' })).toBeNull();
  });
});
