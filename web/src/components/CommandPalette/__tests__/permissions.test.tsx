// DALTON-HOOK(colleague-dispatch): CommandPalette permission gating, loading gate, and thread-scope Ask tests
// DALTON-HOOK(external-share-guard): external member isolation for colleague workspaces/threads
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, queryOptions } from '@tanstack/react-query';
import { renderWithProviders } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import { clientOs } from '@/lib/clientOs';
import type { Workspace } from '@/types/api';
import { CommandPaletteProvider } from '../CommandPaletteProvider';

const state = vi.hoisted(() => ({
  currentWorkspaceId: 'ws-own' as string | undefined,
  resolvingWorkspace: false,
  user: { user_id: 'u-self', email: 'self@dalton.test' } as { user_id: string; email: string } | null,
  userLoading: false,
  teamData: {
    members: [],
    caller_tier: 'internal' as 'admin' | 'internal' | 'external',
  } as {
    members: Array<{
      user_id: string;
      email: string;
      display_name: string;
      workspaces: Array<{ workspace_id: string; user_id: string; owner_name: string; owner_email: string; name: string; shared?: boolean; status?: string }>;
    }>;
    caller_tier?: 'admin' | 'internal' | 'external';
  } | undefined,
  teamLoading: false,
  wsDetails: {} as Record<string, Workspace>,
  allWorkspaces: [] as Workspace[],
  recentThreads: [] as Array<Record<string, unknown>>,
  workspaceThreads: {} as Record<string, Array<Record<string, unknown>>>,
  searchThreads: [] as Array<Record<string, unknown>>,
}));

vi.mock('@/config/daltonAuth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config/daltonAuth')>();
  return {
    ...actual,
    isDaltonAuth: true,
    DALTON_AUTH_MODE: 'local' as const,
  };
});
// DALTON-HOOK(external-share-guard): drive CommandPalette useCallerIdentity and colleague_sharing capability from test state
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  // Everflow's usual set: every capability except the opt-in ones.
  const everflowCapabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(actual.CAPABILITY_IDS.filter((id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id)));
  return {
    ...actual,
    useCapabilities: () => ({
      profile: 'everflow' as const,
      capabilities: everflowCapabilities,
      hasCapability: () => true,
      capabilityState: () => 'on' as const,
      status: 'ready' as const,
      retry: () => {},
      brandName: 'Everflow',
      fingerprint: null,
      tickerLogosEnabled: true,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: false,
      isEverflowBuild: true,
    }),
  };
});
vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const loading = state.teamLoading && !state.teamData;
    const rawTier = state.teamData?.caller_tier;
    const ready = !loading && (rawTier === 'admin' || rawTier === 'internal' || rawTier === 'external');
    const tier = ready ? rawTier : 'unknown';
    const isAdmin = ready && tier === 'admin';
    const isInternal = ready && (tier === 'admin' || tier === 'internal');
    const snapshot = {
      tier,
      status: loading ? 'loading' : ready ? 'ready' : 'error',
      authMode: ready ? 'local' : null,
      isPlatform: false,
      isKnown: ready,
      isConfirming: loading,
      isMultiUserAuth: ready,
      isSingleUserOss: false,
      isAdmin,
      isInternal,
      isExternal: ready && tier === 'external',
      canActAsOwner: isInternal,
      canPublishPublic: isAdmin,
      canInvite: isInternal,
      isTeamCredentialsShared: true,
      canManageCredentials: isAdmin,
      isPm: isAdmin,
      colleagueSharingEnabled: true,
    };
    return {
      ...snapshot,
      getLatestIdentity: () => snapshot,
      isConfirmingNow: () => snapshot.isConfirming,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));
vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: state.user, isLoading: state.userLoading, isError: false }),
}));
vi.mock('@/pages/ChatAgent/components/dalton/TeamSharing', () => ({
  useTeamWorkspaces: () => ({
    data: state.teamData,
    isPending: state.teamLoading,
    isLoading: state.teamLoading,
    isFetching: state.teamLoading,
  }),
  // DALTON-HOOK(colleague-sharing): mirror useColleagueWorkspace detail/error/tier state for CommandPalette permission tests
  useColleagueWorkspace: (workspaceId: string | null | undefined) => {
    const ws = workspaceId ? state.wsDetails[workspaceId] : undefined;
    const ownerId = ws?.user_id ?? null;
    const isColleague = Boolean(ownerId && state.user?.user_id && ownerId !== state.user.user_id);
    const tier = state.teamData?.caller_tier;
    const isInternal = tier === 'admin' || tier === 'internal';
    const isUnavailable = isColleague && (!isInternal || (ws as { can_write?: boolean } | undefined)?.can_write !== true);
    return {
      isColleague,
      isUnavailable,
      accessLost: isColleague && (ws as { can_write?: boolean } | undefined)?.can_write === false,
      canComment: !isUnavailable,
      ownerName: null,
      ownerEmail: null,
    };
  },
}));
vi.mock('@/components/Sidebar/useChatRoute', () => ({
  useChatRoute: () => ({
    currentWorkspaceId: state.currentWorkspaceId,
    currentThreadId: undefined,
    resolvingWorkspace: state.resolvingWorkspace,
  }),
}));
vi.mock('@/hooks/useWorkspace', () => ({
  useWorkspace: (id: string | null | undefined) => ({
    data: id ? state.wsDetails[id] : undefined,
    isPending: false,
    isLoading: false,
  }),
}));
vi.mock('@/hooks/useAllWorkspaces', () => ({
  useAllWorkspaces: () => ({ data: { workspaces: state.allWorkspaces } }),
}));
vi.mock('@/hooks/useHomeWorkspace', () => ({
  homeWorkspaceQuery: () =>
    queryOptions({ queryKey: ['workspaces', 'home'], queryFn: async () => ({ workspace_id: 'home', is_home: true, name: 'Home' }) }),
  useHomeWorkspaceId: () => 'home',
  resolveChatWorkspace: vi.fn(async () => 'home'),
}));
vi.mock('@/lib/dalton/searchApi', () => ({
  fetchGlobalSearch: vi.fn<
    (q: string, limit?: number, signal?: AbortSignal, options?: { workspaceId?: string; includeContent?: boolean }) => Promise<{
      documents: never[];
    }>
  >(async () => ({ documents: [] })),
}));
vi.mock('@/hooks/useSkills', () => ({
  useSkills: () => ({
    data: [{ name: 'earnings-preview', command: 'preview', description: 'Preview earnings', workspace_id: null }],
  }),
}));
vi.mock('@/pages/ChatAgent/utils/api', () => ({
  getRecentThreads: vi.fn(async () => ({ threads: state.recentThreads })),
  getWorkspaceThreads: vi.fn(async (workspaceId: string) => ({
    threads: state.workspaceThreads[workspaceId] ?? [],
  })),
}));
vi.mock('@/api/search', () => ({
  searchConversations: vi.fn(async ({ q }: { q: string }) => {
    const qLower = q.toLowerCase();
    const matched = state.searchThreads.filter((th) =>
      String(th.title ?? '').toLowerCase().includes(qLower),
    );
    return {
      threads: matched,
      turns: [],
      files: [],
      next_cursor: { threads: null, turns: null, files: null },
      failed: [],
    };
  }),
  getSearchPreview: vi.fn(async () => {
    throw new Error('no preview');
  }),
}));
vi.mock('@/hooks/useSymbolSearch', () => ({ useSymbolSearch: () => ({ hits: [], loading: false }) }));
vi.mock('@/lib/quotes', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useQuotes: () => ({ quotes: {} }),
}));
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'light' }) }));
vi.mock('@/hooks/useAppearance', () => ({ useAppearance: () => ({ pickTheme: vi.fn() }) }));
vi.mock('@/components/nav/useNavItems', () => ({ useNavItems: () => [] }));
vi.mock('@/pages/Settings/panels/usePreferenceWrite', () => ({ useSaveFailureToast: () => vi.fn() }));
vi.mock('@/pages/ChatAgent/hooks/useCreateWorkspace', () => ({ useCreateWorkspace: () => vi.fn() }));
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ userId: state.user?.user_id ?? null, logout: vi.fn() }) }));
vi.mock('@/pages/ChatAgent/hooks/useRemoveThread', () => ({ useRemoveThread: () => ({ removeThread: vi.fn() }) }));
vi.mock('@/pages/ChatAgent/components/threadArchiveAction', () => ({
  useArchiveThreadConfirm: () => ({ requestArchive: vi.fn(), dialog: null }),
}));

beforeAll(async () => {
  Object.defineProperty(Element.prototype, 'scrollIntoView', { value: vi.fn(), writable: true });
  await import('../CommandPalette');
}, 30_000);

beforeEach(() => {
  state.currentWorkspaceId = 'ws-own';
  state.resolvingWorkspace = false;
  state.user = { user_id: 'u-self', email: 'self@dalton.test' };
  state.userLoading = false;
  state.teamLoading = false;
  state.allWorkspaces = [
    { workspace_id: 'ws-own', user_id: 'u-self', name: 'Own Semis', status: 'running', is_home: false, created_at: '', updated_at: '' },
  ];
  state.wsDetails = {};
  state.teamData = {
    members: [
      {
        user_id: 'u-colleague',
        email: 'colleague@dalton.test',
        display_name: 'Colleague',
        workspaces: [
          { workspace_id: 'ws-colleague-shared', user_id: 'u-colleague', owner_name: 'Colleague', owner_email: 'colleague@dalton.test', name: 'Colleague Shared', shared: true, status: 'running' },
        ],
      },
    ],
    caller_tier: 'internal',
  };
  state.recentThreads = [
    { thread_id: 't-own', title: 'Own Thread', workspace_id: 'ws-own', thread_user_id: 'u-self', updated_at: '2026-11-10T00:00:00Z' },
    { thread_id: 't-colleague', title: 'Colleague Thread', workspace_id: 'ws-colleague-shared', user_id: 'u-colleague', workspace_owner_id: 'u-colleague', updated_at: '2026-11-11T00:00:00Z' },
  ];
  state.workspaceThreads = {};
  state.searchThreads = [];
});

afterEach(() => {
  vi.clearAllMocks();
});

function openPalette() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  for (const [id, ws] of Object.entries(state.wsDetails)) {
    queryClient.setQueryData(queryKeys.workspaces.detail(id), ws);
  }
  renderWithProviders(
    <CommandPaletteProvider>
      <div />
    </CommandPaletteProvider>,
    { queryClient },
  );
  fireEvent.keyDown(document.activeElement ?? window, {
    key: 'k',
    shiftKey: true,
    ...(clientOs() === 'windows' ? { ctrlKey: true } : { metaKey: true }),
  });
}

describe('CommandPalette permissions & loading gate', () => {
  it('hides colleague workspaces and colleague recent threads for external members', async () => {
    state.teamData = {
      ...state.teamData!,
      caller_tier: 'external',
    };
    openPalette();
    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByRole('combobox');

    await waitFor(() => {
      expect(within(dialog).getByText('Own Thread')).toBeInTheDocument();
    });
    expect(within(dialog).queryByText('Colleague Thread')).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: '@Colleague' } });
    await waitFor(() => {
      expect(within(dialog).queryByText('Colleague RO')).not.toBeInTheDocument();
    });
  });

  it('disables/hides create actions when viewing a colleague workspace where access is revoked (can_write: false)', async () => {
    state.currentWorkspaceId = 'ws-colleague-shared';
    state.wsDetails['ws-colleague-shared'] = {
      workspace_id: 'ws-colleague-shared',
      user_id: 'u-colleague',
      name: 'Colleague Shared',
      status: 'running',
      is_home: false,
      created_at: '',
      updated_at: '',
      can_write: false,
    } as unknown as Workspace;

    openPalette();
    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByRole('combobox');

    expect(within(dialog).queryByText('New thread')).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: 'preview' } });
    await waitFor(() => {
      expect(
        within(dialog).getByText(
          (_, node) =>
            Boolean(node?.classList?.contains('command-palette-title')) &&
            node?.textContent === 'earnings-preview',
        ),
      ).toBeInTheDocument();
    });
    // Ask row must not be offered for a read-only colleague workspace
    expect(within(dialog).queryByText(/Ask “preview”|提问“preview”/i)).not.toBeInTheDocument();
  });

  it('shows Ask when viewing an own writable workspace', async () => {
    state.currentWorkspaceId = 'ws-own';
    openPalette();
    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByRole('combobox');

    await waitFor(() => {
      expect(within(dialog).getByText('New thread')).toBeInTheDocument();
    });

    fireEvent.change(input, { target: { value: 'preview' } });
    await waitFor(() => {
      expect(within(dialog).getByText(/Ask “preview”|提问“preview”/i)).toBeInTheDocument();
    });
  });

  it('hides colleague entries and disables create actions while identity/team permissions load', async () => {
    state.user = null;
    state.userLoading = true;
    state.teamData = undefined;
    state.teamLoading = true;

    openPalette();
    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByRole('combobox');

    await waitFor(() => {
      expect(within(dialog).getByText('Switch to dark theme')).toBeInTheDocument();
    });
    expect(within(dialog).queryByText('New thread')).not.toBeInTheDocument();
    expect(within(dialog).queryByText('Colleague Thread')).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: 'thesis' } });
    expect(within(dialog).queryByText(/Ask “thesis”|提问“thesis”/i)).not.toBeInTheDocument();
  });

  describe('thread-scope Ask permissions via real entry paths (no colleague threads in getRecentThreads)', () => {
    beforeEach(() => {
      state.teamData = {
        members: [
          {
            user_id: 'u-colleague',
            email: 'colleague@dalton.test',
            display_name: 'Colleague',
            workspaces: [
              {
                workspace_id: 'ws-colleague-rw',
                user_id: 'u-colleague',
                owner_name: 'Colleague',
                owner_email: 'colleague@dalton.test',
                name: 'Colleague RW',
                shared: true,
                status: 'running',
              },
            ],
          },
        ],
        caller_tier: 'internal',
      };
      state.wsDetails['ws-colleague-rw'] = {
        workspace_id: 'ws-colleague-rw',
        user_id: 'u-colleague',
        name: 'Colleague RW',
        status: 'running',
        is_home: false,
        created_at: '',
        updated_at: '',
        can_write: true,
      } as unknown as Workspace;
      // Real backend SQL for getRecentThreads never returns colleague-owned threads.
      state.recentThreads = [
        { thread_id: 't-own', title: 'Own Thread', workspace_id: 'ws-own', thread_user_id: 'u-self', updated_at: '2026-11-10T00:00:00Z' },
      ];
      state.workspaceThreads = {
        'ws-colleague-rw': [
          {
            thread_id: 't-colleague-in-rw',
            title: 'Colleague RW Thread',
            workspace_id: 'ws-colleague-rw',
            // Real list rows carry the owner as thread_user_id (COALESCE(t.user_id, w.user_id)).
            thread_user_id: 'u-colleague',
            workspace_owner_id: 'u-colleague',
            updated_at: '2026-11-11T00:00:00Z',
          },
          {
            thread_id: 't-self-in-rw',
            title: 'My Thread In RW',
            workspace_id: 'ws-colleague-rw',
            thread_user_id: 'u-self',
            workspace_owner_id: 'u-colleague',
            updated_at: '2026-11-12T00:00:00Z',
          },
        ],
      };
      state.searchThreads = [
        {
          thread_id: 't-search-colleague',
          title: 'Search Colleague Hit',
          workspace_id: 'ws-colleague-rw',
          workspace_name: 'Colleague RW',
          automation_name: null,
          updated_at: '2026-11-11T00:00:00Z',
          is_pinned: false,
          has_title: true,
          // Search hits carry no owner field (web/src/api/search.ts), so the guard falls back to workspace rules.
          match: [[0, 6]],
        },
        {
          thread_id: 't-search-unknown',
          title: 'Unknown Owner Hit',
          workspace_id: 'ws-colleague-rw',
          workspace_name: 'Colleague RW',
          automation_name: null,
          updated_at: '2026-11-11T00:00:00Z',
          is_pinned: false,
          has_title: true,
          match: [[0, 7]],
        },
      ];
    });

    it('shows Ask after drilling down into shared colleague workspace and Tab-scoping into a colleague thread', async () => {
      openPalette();
      const dialog = await screen.findByRole('dialog');
      const input = within(dialog).getByRole('combobox');

      fireEvent.change(input, { target: { value: '@Colleague RW' } });
      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /Colleague RW/i })).toHaveAttribute('aria-selected', 'true');
      });
      fireEvent.keyDown(input, { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /Colleague RW Thread/i })).toBeInTheDocument();
      });
      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'Colleague RW Thread' } });
      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /^Colleague RW Thread/i })).toHaveAttribute('aria-selected', 'true');
      });
      fireEvent.keyDown(within(dialog).getByRole('combobox'), { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'follow up' } });
      await waitFor(() => {
        expect(within(dialog).getByText(/Ask “follow up”|提问“follow up”/i)).toBeInTheDocument();
      });
    });

    it('shows Ask when Tab-scoping into a shared colleague thread returned by server search', async () => {
      openPalette();
      const dialog = await screen.findByRole('dialog');
      const input = within(dialog).getByRole('combobox');

      fireEvent.change(input, { target: { value: 'Search Colleague Hit' } });
      await waitFor(
        () => {
          expect(within(dialog).getByRole('option', { name: /Search Colleague Hit.*Colleague RW/i })).toHaveAttribute('aria-selected', 'true');
        },
        { timeout: 2500 },
      );
      fireEvent.keyDown(input, { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'follow up' } });
      await waitFor(() => {
        expect(within(dialog).getByText(/Ask “follow up”|提问“follow up”/i)).toBeInTheDocument();
      });
    });

    it('shows Ask inside own thread drilled down in an rw colleague workspace', async () => {
      openPalette();
      const dialog = await screen.findByRole('dialog');
      const input = within(dialog).getByRole('combobox');

      fireEvent.change(input, { target: { value: '@Colleague RW' } });
      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /Colleague RW/i })).toHaveAttribute('aria-selected', 'true');
      });
      fireEvent.keyDown(input, { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /My Thread In RW/i })).toBeInTheDocument();
      });
      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'My Thread In RW' } });
      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /^My Thread In RW/i })).toHaveAttribute('aria-selected', 'true');
      });
      fireEvent.keyDown(within(dialog).getByRole('combobox'), { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'follow up' } });
      await waitFor(() => {
        expect(within(dialog).getByText(/Ask “follow up”|提问“follow up”/i)).toBeInTheDocument();
      });
    });

    it('shows Ask inside a thread in own workspace', async () => {
      openPalette();
      const dialog = await screen.findByRole('dialog');
      const input = within(dialog).getByRole('combobox');

      await waitFor(() => {
        expect(within(dialog).getByText('Own Thread')).toBeInTheDocument();
      });
      fireEvent.change(input, { target: { value: 'Own Thread' } });
      await waitFor(() => {
        expect(within(dialog).getByRole('option', { name: /^Own Thread/i })).toHaveAttribute('aria-selected', 'true');
      });
      fireEvent.keyDown(input, { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'follow up' } });
      await waitFor(() => {
        expect(within(dialog).getByText(/Ask “follow up”|提问“follow up”/i)).toBeInTheDocument();
      });
    });

    it('shows Ask in a shared colleague workspace thread even when thread owner is not in search hit', async () => {
      openPalette();
      const dialog = await screen.findByRole('dialog');
      const input = within(dialog).getByRole('combobox');

      fireEvent.change(input, { target: { value: 'Unknown Owner Hit' } });
      await waitFor(
        () => {
          expect(within(dialog).getByRole('option', { name: /Unknown Owner Hit.*Colleague RW/i })).toHaveAttribute('aria-selected', 'true');
        },
        { timeout: 2500 },
      );
      fireEvent.keyDown(input, { key: 'Tab' });
      await waitFor(() => {
        expect(within(dialog).getByRole('combobox')).toHaveValue('');
      });

      fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: 'follow up' } });
      await waitFor(() => {
        expect(within(dialog).getByText(/Ask “follow up”|提问“follow up”/i)).toBeInTheDocument();
      });
    });
  });
});
