import { describe, it, expect, vi, beforeEach, onTestFinished } from 'vitest';
import { daltonBuildMock } from '@/test/mocks/daltonAuth'; // DALTON-HOOK(test-isolation)
import { localAuthMock } from '@/test/mocks/auth'; // DALTON-HOOK(test-isolation)
vi.mock('@/contexts/AuthContext', (importOriginal) => localAuthMock(importOriginal)); // DALTON-HOOK(test-isolation)
import { render, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import i18n from '@/i18n';
import { renderWithProviders, renderHookWithProviders, createTestQueryClient } from '@/test/utils';
import { LOCAL_USER_ID } from '@/config/localUser';
import { queryKeys } from '@/lib/queryKeys';
import { workspaceDetailQuery } from '@/pages/ChatAgent/utils/workspaceQueries';
import { createEditDraftStore } from '@/pages/ChatAgent/hooks/utils/editDrafts';
import type { useChatMessages as useChatMessagesType } from '@/pages/ChatAgent/hooks/useChatMessages';
import type { CommentSendListener } from '@/pages/ChatAgent/hooks/utils/requestKey';
import type { ChatMessage } from '@/types/chat';

// DALTON-HOOK(standalone-core): Everflow capability fallback
// With no capability answer seeded in the query cache, read the capabilities an
// Everflow deployment reports (every capability except the opt-in ones): the
// test build is an upstream one, which turns Dalton-only capabilities off.
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  const capabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(
    actual.CAPABILITY_IDS.filter(
      (id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id),
    ),
  );
  const everflow = {
    capabilities,
    hasCapability: (req: import('@/hooks/useCapabilities').CapabilityRequirement) =>
      actual.hasRequiredCapability(capabilities, req),
    capabilityState: (id: import('@/hooks/useCapabilities').CapabilityId) =>
      (capabilities.has(id) ? 'on' as const : 'off' as const),
    status: 'ready' as const,
  };
  return {
    ...actual,
    useCapabilities: (options?: { enabled?: boolean }) => {
      // DALTON-HOOK(test-isolation): the brand mock makes this a Dalton build; read only seeded answers.
      const result = actual.useCapabilities({ ...options, enabled: false });
      return result.isLoaded ? result : { ...result, ...everflow };
    },
  };
});

vi.mock('@/components/ui/dropdown-menu', () => ({
  // upstream's context menu reads these class constants from the dropdown module
  DESTRUCTIVE_ITEM: 'text-destructive',
  ITEM_BOX: 'flex items-center gap-2',
  ITEM_HIGHLIGHT: 'focus:bg-accent',
  DropdownMenu: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="dropdown-menu">{children}</div>
  ),
  DropdownMenuTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  DropdownMenuContent: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="dropdown-menu-content">{children}</div>
  ),
  DropdownMenuItem: ({
    children,
    onSelect,
    ...props
  }: {
    children: React.ReactNode;
    onSelect?: (e: Event) => void;
    disabled?: boolean;
  }) => (
    <button
      type="button"
      onClick={() => onSelect?.(new Event('select'))}
      {...props}
    >
      {children}
    </button>
  ),
  DropdownMenuLabel: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DropdownMenuSeparator: () => <hr />,
  DropdownMenuSub: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DropdownMenuSubTrigger: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DropdownMenuSubContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

const mockDaltonAuth = vi.hoisted(() => ({ isDaltonAuth: true }));
vi.mock('@/config/brand', (importOriginal) => daltonBuildMock(importOriginal, () => mockDaltonAuth.isDaltonAuth)); // DALTON-HOOK(test-isolation)

vi.mock('@/config/daltonAuth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config/daltonAuth')>();
  return {
    ...actual,
    get isDaltonAuth() {
      return mockDaltonAuth.isDaltonAuth;
    },
    get DALTON_AUTH_MODE() {
      return mockDaltonAuth.isDaltonAuth ? 'local' : 'oss';
    },
  };
});

const mockApiGet = vi.hoisted(() => vi.fn());
const mockApiPost = vi.hoisted(() => vi.fn());
const mockApiPut = vi.hoisted(() => vi.fn());
vi.mock('@/api/client', () => ({
  api: {
    defaults: { baseURL: 'http://localhost:8000' },
    get: (...args: unknown[]) => mockApiGet(...args),
    post: (...args: unknown[]) => mockApiPost(...args),
    put: (...args: unknown[]) => mockApiPut(...args),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

const mockGrantRefetch = vi.hoisted(() => vi.fn());
const mockGrantResult = vi.hoisted(() => ({
  data: undefined as { prefix: string; expiresAt: number } | undefined,
}));
const mockGrant = vi.hoisted(() => vi.fn());
vi.mock('@/hooks/useWorkspaceFileGrant', () => ({
  useWorkspaceFileGrant: (wsId: string | null | undefined) => {
    mockGrant(wsId);
    return { data: wsId ? mockGrantResult.data : undefined, error: null, refetch: mockGrantRefetch };
  },
}));

const mockShareLinkResult = vi.hoisted(() => ({
  data: undefined as { code: string } | undefined,
}));
const mockShareLink = vi.hoisted(() => vi.fn());
vi.mock('@/hooks/useShareLink', () => ({
  useSharedLinks: () => ({ data: [] }),
  useShareLink: (wsId: string | null | undefined, target: unknown) => {
    mockShareLink(wsId, target);
    return { data: wsId ? mockShareLinkResult.data : undefined };
  },
}));

// #666: the served-HTML path reads a file's artifact record instead of a
// share link — useOwnedArtifact makes one (owner only), useArtifactByPath
// looks an existing one up (a read-only sibling's page).
const mockArtifactByPathResult = vi.hoisted(() => ({
  data: undefined as { code: string; url: string } | undefined,
}));
const mockOwnedArtifact = vi.hoisted(() => vi.fn());
const mockArtifactByPath = vi.hoisted(() => vi.fn());
vi.mock('@/hooks/useArtifact', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useArtifact')>();
  return {
    ...actual,
    useOwnedArtifact: (...args: unknown[]) => {
      mockOwnedArtifact(...args);
      return { record: undefined, error: null, fetching: false };
    },
    useArtifactRecord: (wsId: string | null | undefined) => {
      mockArtifactByPath(wsId);
      return { data: wsId ? mockArtifactByPathResult.data : undefined };
    },
    useArtifactBinding: () => ({ bind: { mutate: vi.fn() }, unbind: { mutate: vi.fn() } }),
  };
});

const STABLE_THEME = vi.hoisted(() => ({
  theme: 'dark' as const,
  setTheme: vi.fn(),
  toggleTheme: vi.fn(),
}));
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => STABLE_THEME,
}));

const mockSendMessage = vi.hoisted(() => vi.fn());
const mockApproveCreateWorkspace = vi.hoisted(() => vi.fn());
const mockApprovePTCAgent = vi.hoisted(() => vi.fn());
const mockAnswerQuestion = vi.hoisted(() => vi.fn());
const mockMessages = vi.hoisted(() => ({ current: [] as ChatMessage[] }));
const capturedWorkflowOnStop = vi.hoisted(() => ({ current: undefined as (() => void) | undefined }));

const STABLE_CHAT_HELPERS = vi.hoisted(() => ({
  liveMessages: {
    get: () => mockMessages.current,
    subscribe: () => () => {},
  },
  // DALTON-HOOK(team-sharing): the history window is a snapshot plus load and backfill
  olderHistory: {
    snapshot: { status: 'idle' as const, aligned: false, hasAhead: false },
    load: vi.fn(() => Promise.resolve()),
    backfill: vi.fn(() => Promise.resolve()),
  },
  threadModels: [] as string[],
  stopWorkflow: vi.fn(() => Promise.resolve()),
  stopCompaction: vi.fn(() => Promise.resolve()),
  handleEditMessage: vi.fn(() => Promise.resolve()),
  handleRegenerate: vi.fn(() => Promise.resolve()),
  handleRetry: vi.fn(() => Promise.resolve()),
  clearReturnedSteering: vi.fn(),
  clearReturnedEdit: vi.fn(),
  handleRejectCreateWorkspace: vi.fn(() => Promise.resolve()),
  handleApproveStartQuestion: vi.fn(() => Promise.resolve()),
  handleRejectStartQuestion: vi.fn(() => Promise.resolve()),
  handleRejectAnalyst: vi.fn(() => Promise.resolve()),
  handleApproveSecretaryAction: vi.fn(() => Promise.resolve()),
  handleRejectSecretaryAction: vi.fn(() => Promise.resolve()),
  // DALTON-HOOK(watchlist): watchlist confirmation mock handlers
  handleApproveWatchlistAction: vi.fn(() => Promise.resolve()),
  handleRejectWatchlistAction: vi.fn(() => Promise.resolve()),
  handleResumeCreditPause: vi.fn(() => Promise.resolve()),
  handleApproveToolCall: vi.fn(() => Promise.resolve()),
  handleRejectToolCall: vi.fn(() => Promise.resolve()),
  handleSkipQuestion: vi.fn(() => Promise.resolve()),
  feedbackByTurn: {},
  handleThumbUp: vi.fn(() => Promise.resolve(null)),
  handleThumbDown: vi.fn(() => Promise.resolve(null)),
  clearFallbackSuggestion: vi.fn(),
  setIsCompacting: vi.fn(),
  reportBackOwedThreads: [] as import('@/pages/ChatAgent/utils/api/messages').ReportBackOwedThread[],
  reportBackOwedKinds: null as import('@/pages/ChatAgent/utils/api/messages').OwedReportKind[] | null,
  isOwnRun: () => false,
  reconnectIfStaleRun: vi.fn(),
  insertNotification: vi.fn(),
  getSubagentHistory: () => null,
  getTaskRuns: () => [],
  putTaskRun: vi.fn(),
  subagentHistoryEntries: {},
  resolveSubagentIdToAgentId: (id: string) => id,
  cancelComputerWait: vi.fn(),
  queuedTurns: [],
  sendQueuedNow: vi.fn(),
  editQueued: vi.fn(),
  cancelQueued: vi.fn(),
  hydrateTaskTranscript: vi.fn(() => Promise.resolve(null)),
  sendSubagentInstruction: vi.fn(() => Promise.resolve()),
}));
const STABLE_EDIT_DRAFTS = createEditDraftStore(() => 'th-1');

// #666: the chat tells its comment sends' outcomes to whoever subscribes.
// The mock holds real listeners and honors the unsubscribe contract — with
// no comment sends in these tests, none is ever told, like the quiet hook.
const commentSendListeners = vi.hoisted(() => new Set<CommentSendListener>());

vi.mock('@/pages/ChatAgent/hooks/useChatMessages', () => ({
  useChatMessages: (): ReturnType<typeof useChatMessagesType> => ({
    messages: mockMessages.current,
    liveMessages: STABLE_CHAT_HELPERS.liveMessages,
    forkDivider: null,
    isLoading: false,
    turnStatus: { workspaceStarting: false, turnHeld: null, cliQueue: null, computerAway: false },
    hasActiveSubagents: false,
    isLoadingHistory: false,
    historyLoadFailed: false,
    isLoadingThread: false,
    olderHistory: STABLE_CHAT_HELPERS.olderHistory,
    isReconnecting: false,
    messageError: null,
    // DALTON-HOOK(team-sharing): upstream #748 feedback follow-up fields
    handleThumbDownFollowUp: vi.fn(),
    feedbackLoading: false,
    threadId: 'th-1',
    isShared: true,
    activeTurnHold: null,
    threadModels: STABLE_CHAT_HELPERS.threadModels,
    activeTurnModel: null,
    createdThreadId: null,
    createdThreadTuning: null,
    marketWatch: null,
    handleSendMessage: mockSendMessage,
    stopWorkflow: STABLE_CHAT_HELPERS.stopWorkflow,
    stopCompaction: STABLE_CHAT_HELPERS.stopCompaction,
    handleEditMessage: STABLE_CHAT_HELPERS.handleEditMessage,
    handleRegenerate: STABLE_CHAT_HELPERS.handleRegenerate,
    handleRetry: STABLE_CHAT_HELPERS.handleRetry,
    returnedSteering: null,
    clearReturnedSteering: STABLE_CHAT_HELPERS.clearReturnedSteering,
    returnedEdit: null,
    clearReturnedEdit: STABLE_CHAT_HELPERS.clearReturnedEdit,
    editDrafts: STABLE_EDIT_DRAFTS,
    pendingInterrupt: null,
    handleApproveCreateWorkspace: mockApproveCreateWorkspace,
    handleRejectCreateWorkspace: STABLE_CHAT_HELPERS.handleRejectCreateWorkspace,
    handleApproveStartQuestion: STABLE_CHAT_HELPERS.handleApproveStartQuestion,
    handleRejectStartQuestion: STABLE_CHAT_HELPERS.handleRejectStartQuestion,
    handleApproveAnalyst: mockApprovePTCAgent,
    handleRejectAnalyst: STABLE_CHAT_HELPERS.handleRejectAnalyst,
    handleApproveSecretaryAction: STABLE_CHAT_HELPERS.handleApproveSecretaryAction,
    handleRejectSecretaryAction: STABLE_CHAT_HELPERS.handleRejectSecretaryAction,
    // DALTON-HOOK(watchlist): expose mock watchlist confirmation handlers
    handleApproveWatchlistAction: STABLE_CHAT_HELPERS.handleApproveWatchlistAction,
    handleRejectWatchlistAction: STABLE_CHAT_HELPERS.handleRejectWatchlistAction,
    handleResumeCreditPause: STABLE_CHAT_HELPERS.handleResumeCreditPause,
    handleApproveToolCall: STABLE_CHAT_HELPERS.handleApproveToolCall,
    handleRejectToolCall: STABLE_CHAT_HELPERS.handleRejectToolCall,
    handleAnswerQuestion: mockAnswerQuestion,
    handleSkipQuestion: STABLE_CHAT_HELPERS.handleSkipQuestion,
    feedbackByTurn: STABLE_CHAT_HELPERS.feedbackByTurn,
    handleThumbUp: STABLE_CHAT_HELPERS.handleThumbUp,
    handleThumbDown: STABLE_CHAT_HELPERS.handleThumbDown,
    fallbackSuggestion: null,
    clearFallbackSuggestion: STABLE_CHAT_HELPERS.clearFallbackSuggestion,
    modelStatus: null,
    isCompacting: false,
    compactionTokens: null,
    setIsCompacting: STABLE_CHAT_HELPERS.setIsCompacting,
    queuedSend: false,
    watchCommentSends: (listener: CommentSendListener) => {
      commentSendListeners.add(listener);
      return () => {
        commentSendListeners.delete(listener);
      };
    },
    returnedDraft: null,
    // #662 (sync3 B12): the cold-summary hint and its per-thread setters,
    // idle here — no thread in these cases is owed a summary.
    nextSummary: null,
    forThread: () => ({ setNextSummary: vi.fn(), insertNotification: vi.fn(), landCompaction: vi.fn() }),
    clearReturnedDraft: () => {},
    awaitingReportBack: false,
    reportBackOwed: false,
    reportBackOwedThreads: STABLE_CHAT_HELPERS.reportBackOwedThreads,
    reportBackOwedKinds: STABLE_CHAT_HELPERS.reportBackOwedKinds,
    isOwnRun: STABLE_CHAT_HELPERS.isOwnRun,
    reconnectIfStaleRun: STABLE_CHAT_HELPERS.reconnectIfStaleRun,
    tokenUsage: null,
    insertNotification: STABLE_CHAT_HELPERS.insertNotification,
    getSubagentHistory: STABLE_CHAT_HELPERS.getSubagentHistory,
    getTaskRuns: STABLE_CHAT_HELPERS.getTaskRuns,
    putTaskRun: STABLE_CHAT_HELPERS.putTaskRun,
    subagentHistoryEntries: STABLE_CHAT_HELPERS.subagentHistoryEntries,
    resolveSubagentIdToAgentId: STABLE_CHAT_HELPERS.resolveSubagentIdToAgentId,
    cancelComputerWait: STABLE_CHAT_HELPERS.cancelComputerWait,
    queuedTurns: STABLE_CHAT_HELPERS.queuedTurns,
    sendQueuedNow: STABLE_CHAT_HELPERS.sendQueuedNow,
    editQueued: STABLE_CHAT_HELPERS.editQueued,
    cancelQueued: STABLE_CHAT_HELPERS.cancelQueued,
    hydrateTaskTranscript: STABLE_CHAT_HELPERS.hydrateTaskTranscript,
    sendSubagentInstruction: STABLE_CHAT_HELPERS.sendSubagentInstruction,
    retryHistory: vi.fn(),
    readShare: async <T,>(_sideId: string, _signal: AbortSignal, read: () => Promise<T>) => read(),
  }),
}));

vi.mock('@/pages/ChatAgent/components/WorkflowRunDetail', () => ({
  default: ({ onStop }: { onStop?: () => void }) => {
    capturedWorkflowOnStop.current = onStop;
    return (
      <div data-testid="mock-workflow-run-detail">
        {onStop && <button data-testid="workflow-stop-btn" onClick={onStop}>Stop</button>}
      </div>
    );
  },
}));

const STABLE_CARD_STATE = vi.hoisted(() => ({
  cards: {
    'subagent-task:wf-1': {
      subagentData: {
        id: 'task:wf-1',
        taskId: 'wf-1',
        type: 'workflow',
        status: 'running',
        title: 'Workflow Run',
        messages: [],
      },
    },
  },
  updateTodoListCard: vi.fn(),
  updateSubagentCard: vi.fn(),
  finalizePendingTodos: vi.fn(),
  clearSubagentCards: vi.fn(),
}));

vi.mock('@/pages/ChatAgent/hooks/useCardState', () => ({
  useCardState: () => STABLE_CARD_STATE,
}));

import {
  TeamWorkspacesSection,
  ColleagueWorkspaceBanner,
  UnavailableWorkspaceComposer,
  useColleagueWorkspace,
  useTeamWorkspaces,
  type TeamWorkspacesResponse,
} from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { WorkspaceSharingModal } from '@/pages/ChatAgent/components/dalton/WorkspaceSharingModal';
import { usePanelFiles } from '@/pages/ChatAgent/components/chatView/usePanelFiles';
import { usePanelTarget } from '@/pages/ChatAgent/components/filePanel/usePanelTarget';
import { PreviewPanes } from '@/pages/ChatAgent/components/filePanel/PreviewPanes';
import { PreviewCrumbs } from '@/pages/ChatAgent/components/filePanel/PreviewCrumbs';
import { usePreviews } from '@/pages/ChatAgent/components/filePanel/usePreviews';
import { StoreTab } from '@/pages/ChatAgent/components/filePanel/StoreTab';
import FilePanel from '@/pages/ChatAgent/components/FilePanel';
import FileHeaderActions from '@/pages/ChatAgent/components/FileHeaderActions';
import type { PanelAccess } from '@/pages/ChatAgent/components/filePanel/types';
import HtmlViewer from '@/pages/ChatAgent/components/viewers/HtmlViewer';
import ChatView from '@/pages/ChatAgent/components/ChatView';
import ThreadCard from '@/pages/ChatAgent/components/ThreadCard';
import { ThreadTreeRow } from '@/pages/ChatAgent/components/navThreadRow';
import { WorkspaceTreeRow } from '@/pages/ChatAgent/components/NavigationRows';
// DALTON-HOOK(colleague-dispatch): nav permission resolvers live in the Dalton module
import {
  resolveNavThreadPermissions,
  resolveNavWorkspacePermissions,
} from '@/lib/dalton/navPermissions';
import { useActiveThreadPublisher } from '@/lib/threadLifecycle/useActiveThreadPublisher';
import {
  applyFeedEvent,
  applySnapshot,
  resetThreadLifecycle,
  seedFromListRows,
  useThreadFlags,
} from '@/lib/threadLifecycle/store';

const STABLE_WORKSPACE_FILES = vi.hoisted(() => ({
  files: ['results/nvda_memo.md', 'data/revenue.csv'],
  loading: false,
  error: null,
  refresh: vi.fn(),
}));

vi.mock('@/pages/ChatAgent/hooks/useWorkspaceFiles', () => ({
  useWorkspaceFiles: () => STABLE_WORKSPACE_FILES,
}));

const SAMPLE_TEAM_RESPONSE: TeamWorkspacesResponse = {
  caller_tier: 'internal',
  members: [
    {
      user_id: 'u-richard',
      email: 'richard.lu@dalton.test',
      display_name: 'Richard Lu',
      workspaces: [
        {
          workspace_id: 'ws-richard-1',
          user_id: 'u-richard',
          owner_name: 'Richard Lu',
          owner_email: 'richard.lu@dalton.test',
          name: 'NVDA Deep Dive',
          status: 'stopped',
          updated_at: '2026-04-20T12:00:00Z',
        },
        {
          workspace_id: 'ws-richard-2',
          user_id: 'u-richard',
          owner_name: 'Richard Lu',
          owner_email: 'richard.lu@dalton.test',
          name: 'META Q1 Review',
          status: 'running',
          updated_at: '2026-04-20T15:00:00Z',
        },
      ],
    },
    {
      user_id: 'u-rex',
      email: 'rex.yuan@dalton.test',
      display_name: 'Rex Yuan',
      workspaces: [
        {
          workspace_id: 'ws-rex-1',
          user_id: 'u-rex',
          owner_name: 'Rex Yuan',
          owner_email: 'rex.yuan@dalton.test',
          name: 'TSMC Supply Chain',
          status: 'stopped',
          updated_at: '2026-04-19T10:00:00Z',
        },
      ],
    },
  ],
};

const SAMPLE_INTERNAL_CREDS = {
  sharing: 'team' as const,
  enabled: true,
  holder_user_id: null,
  credential_user_id: LOCAL_USER_ID,
  is_pm: false,
  can_disconnect: false,
  can_invite: true,
  caller_tier: 'internal' as const,
  colleague_sharing_enabled: true,
  auth_mode: 'local' as const,
};

describe('Dalton Team Sharing', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetThreadLifecycle();
    mockDaltonAuth.isDaltonAuth = true;
    mockGrantResult.data = undefined;
    mockShareLinkResult.data = undefined;
    mockMessages.current = [];
    mockApiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dalton/credentials/status') {
        return Promise.resolve({ data: SAMPLE_INTERNAL_CREDS });
      }
      return Promise.resolve({ data: SAMPLE_TEAM_RESPONSE });
    });
    mockApiPost.mockResolvedValue({ data: {} });
    Element.prototype.scrollTo = vi.fn();
  });

  it('groups team workspaces by colleague and collapses each colleague group by default', async () => {
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    onTestFinished(async () => {
      await i18n.changeLanguage('en-US');
    });

    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);
    queryClient.setQueryData(queryKeys.workspaces.team(), SAMPLE_TEAM_RESPONSE);

    renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient,
    });

    expect(screen.getByTestId('team-workspaces-section')).toBeInTheDocument();
    expect(screen.getByText('团队')).toBeInTheDocument();

    const richardToggle = screen.getByTestId('team-member-toggle-u-richard');
    const rexToggle = screen.getByTestId('team-member-toggle-u-rex');
    expect(richardToggle).toHaveAttribute('aria-expanded', 'false');
    expect(rexToggle).toHaveAttribute('aria-expanded', 'false');

    // Workspaces are hidden while collapsed by default
    expect(screen.queryByText('NVDA Deep Dive')).toBeNull();
    expect(screen.queryByText('META Q1 Review')).toBeNull();
    expect(screen.queryByText('TSMC Supply Chain')).toBeNull();

    // Expand Richard Lu -> only Richard's workspaces appear; Rex's remain collapsed
    fireEvent.click(richardToggle);
    expect(richardToggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('NVDA Deep Dive')).toBeInTheDocument();
    expect(screen.getByText('META Q1 Review')).toBeInTheDocument();
    expect(screen.queryByText('TSMC Supply Chain')).toBeNull();

    // Collapse the entire Team section
    const sectionToggle = screen.getByTestId('team-section-toggle');
    fireEvent.click(sectionToggle);
    expect(sectionToggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('team-members-list')).toBeNull();
  });

  it('does not render team section when isDaltonAuth is false', () => {
    mockDaltonAuth.isDaltonAuth = false;
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);
    queryClient.setQueryData(queryKeys.workspaces.team(), SAMPLE_TEAM_RESPONSE);

    renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient,
    });

    expect(screen.queryByTestId('team-workspaces-section')).toBeNull();
  });

  it('resolves colleague workspace banner and revoked composer in zh-CN', async () => {
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    onTestFinished(async () => {
      await i18n.changeLanguage('en-US');
    });

    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);
    queryClient.setQueryData(queryKeys.workspaces.team(), SAMPLE_TEAM_RESPONSE);
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });

    const { result } = renderHookWithProviders(
      () =>
        useColleagueWorkspace('ws-richard-1', {
          user_id: 'u-richard',
          name: 'NVDA Deep Dive',
          can_write: true,
        }),
      { queryClient },
    );

    expect(result.current.isColleague).toBe(true);
    expect(result.current.isUnavailable).toBe(false);
    expect(result.current.ownerName).toBe('Richard Lu');

    const { result: panelResult } = renderHookWithProviders(
      () =>
        usePanelFiles({
          isHome: false,
          workspaceId: 'ws-richard-1',
          workspaceName: 'NVDA Deep Dive',
          includeSystem: false,
          readOnly: result.current.isUnavailable,
          isColleague: result.current.isColleague,
        }),
      { queryClient },
    );
    expect(panelResult.current.panelAccess.readOnly).toBe(false);
    expect(panelResult.current.panelAccess.teamReadOnly).toBe(true);
    expect(panelResult.current.panelAccess.singleFileMode).toBe(false);

    renderWithProviders(
      <div>
        <ColleagueWorkspaceBanner ownerName={result.current.ownerName} />
        <UnavailableWorkspaceComposer />
      </div>,
      { queryClient },
    );

    expect(screen.getByTestId('colleague-workspace-banner')).toHaveTextContent(
      'Richard Lu 的工作区',
    );
    const input = screen.getByLabelText('当前不可输入') as HTMLInputElement;
    const sendBtn = screen.getByRole('button', { name: '发送' }) as HTMLButtonElement;
    expect(input.disabled).toBe(true);
    expect(sendBtn.disabled).toBe(true);
  });

  it('defaults useColleagueWorkspace to unavailable before workspace row returns', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.workspaces.team(), { members: [] });
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });

    // Workspace row not loaded yet -> fail-closed as unavailable
    const { result: pendingResult } = renderHookWithProviders(
      () => useColleagueWorkspace('ws-unknown-yet', undefined),
      { queryClient },
    );
    expect(pendingResult.current.isUnavailable).toBe(true);

    // Once workspace row loads and belongs to currentUser -> writable
    const { result: ownerResult } = renderHookWithProviders(
      () =>
        useColleagueWorkspace('ws-own', {
          user_id: 'u-chao',
          name: 'My Own Workspace',
        }),
      { queryClient },
    );
    expect(ownerResult.current.isColleague).toBe(false);
    expect(ownerResult.current.isUnavailable).toBe(false);
  });

  it('localizes colleague fallback ownerName in useColleagueWorkspace across en-US and zh-CN', async () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.workspaces.team(), {
      members: [
        {
          user_id: 'u-anon',
          email: '',
          display_name: '',
          workspaces: [
            {
              workspace_id: 'ws-anon-colleague',
              user_id: 'u-anon',
              owner_name: '',
              owner_email: '',
              name: 'Anonymous Colleague WS',
              shared: true,
            },
          ],
        },
      ],
    });
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });

    try {
      await i18n.changeLanguage('en-US');
      const { result: enRes } = renderHookWithProviders(
        () => useColleagueWorkspace('ws-anon-colleague', undefined),
        { queryClient },
      );
      expect(enRes.current.ownerName).toBe(i18n.t('dalton.sharing.colleagueFallback'));

      await i18n.changeLanguage('zh-CN');
      const { result: zhRes } = renderHookWithProviders(
        () => useColleagueWorkspace('ws-anon-colleague', undefined),
        { queryClient },
      );
      expect(zhRes.current.ownerName).toBe(i18n.t('dalton.sharing.colleagueFallback'));
    } finally {
      await i18n.changeLanguage('en-US');
    }
  });

  it('renders HtmlViewer in colleague teamReadOnly mode via sandboxed srcDoc without requesting owner-only credentials', () => {
    const queryClient = createTestQueryClient();
    // #666 moved the credential reads out of the viewer into the header's
    // served-HTML hook, so the gate is pinned where it now lives: a mirror
    // access mints no owner file grant and makes no artifact record.
    renderWithProviders(
      <div>
        <HtmlViewer
          content="<html><body><h1>Mirror Report</h1></body></html>"
          fileName="report.html"
          workspaceId="ws-richard-1"
          filePath="results/report.html"
          teamReadOnly={true}
        />
        <FileHeaderActions
          selectedFile="results/report.html"
          isEditing={false}
          workspaceId="ws-richard-1"
          fileContent="<html><body><h1>Mirror Report</h1></body></html>"
          fileMime="text/html"
          canEdit={false}
          onStartEdit={vi.fn()}
          onOpenExportModal={vi.fn()}
          triggerDownloadFn={vi.fn(() => Promise.resolve())}
          canDownload={true}
          readFileFullFn={vi.fn(() => Promise.resolve({ content: '' }))}
          access={{ kind: 'readOnly', mirror: true }}
          editorRef={{ current: null }}
          canUndo={false}
          canRedo={false}
          hasUnsavedChanges={false}
          showDiff={false}
          setShowDiff={vi.fn()}
          isSaving={false}
          saveError={null}
          onSave={vi.fn()}
          onCancelEdit={vi.fn()}
        />
      </div>,
      { queryClient },
    );

    // No owner file grant for a teammate's mirror panel, and no artifact
    // record made for it (the owner-only create path receives null).
    expect(mockGrant).toHaveBeenCalledWith(null);
    expect(mockOwnedArtifact).toHaveBeenCalledWith(null, { kind: 'file', path: 'results/report.html' });

    const iframe = screen.getByTitle('report.html') as HTMLIFrameElement;
    expect(iframe).toBeInTheDocument();
    expect(iframe.getAttribute('sandbox')).toContain('allow-scripts');
    expect(iframe.getAttribute('sandbox')).not.toContain('allow-same-origin');
    expect(iframe.getAttribute('srcdoc')).toContain('Mirror Report');
  });

  it('an rw colleague opens HTML through the mirror with no publish entry (B11 r4)', async () => {
    // An rw colleague may write files, but is not the workspace's owner:
    // the panel reads readOnly+mirror, so the owner grant is never minted and
    // no publish or comment surface appears.
    const queryClient = createTestQueryClient();
    const { unmount } = renderWithProviders(
      <FilePanel
        workspaceId="ws-richard-1"
        onClose={vi.fn()}
        files={['report.html']}
        readOnly={false}
        teamReadOnly={true}
        apiAdapter={{
          readFileFull: async () => ({
            content: '<html><body><h1>RW Mirror</h1></body></html>',
          }),
        }}
      />,
      { queryClient },
    );

    const item = await screen.findByText('report.html');
    await act(async () => {
      fireEvent.click(item);
    });

    const iframe = await screen.findByTitle('report.html');
    expect(iframe.getAttribute('srcdoc')).toContain('RW Mirror');
    expect(iframe.getAttribute('sandbox')).not.toContain('allow-same-origin');
    // No publish entry and no owner grant for a teammate's panel.
    expect(screen.queryByTitle(/^(分享|Share)$/)).toBeNull();
    expect(mockGrant).toHaveBeenCalledWith(null);
    unmount();
  });

  it('an external member sees only a stop entry for an already-public link (B11 r4)', async () => {
    const queryClient = createTestQueryClient();

    const renderHeader = () =>
      renderWithProviders(
        <FileHeaderActions
          selectedFile="brief.html"
          isEditing={false}
          workspaceId="ws-ext-1"
          fileContent="<html><body><h1>External Brief</h1></body></html>"
          fileMime="text/html"
          canEdit={false}
          onStartEdit={vi.fn()}
          onOpenExportModal={vi.fn()}
          triggerDownloadFn={vi.fn(() => Promise.resolve())}
          canDownload={false}
          readFileFullFn={vi.fn(() => Promise.resolve({ content: '' }))}
          access={{ kind: 'readOnly' }}
          openUnshareOnly={(path) => void path}
          editorRef={{ current: null }}
          canUndo={false}
          canRedo={false}
          hasUnsavedChanges={false}
          showDiff={false}
          setShowDiff={vi.fn()}
          isSaving={false}
          saveError={null}
          onSave={vi.fn()}
          onCancelEdit={vi.fn()}
        />,
        { queryClient },
      );

    // The link is public: stop sharing shows, publish never does.
    mockArtifactByPathResult.data = {
      code: 'ext1',
      url: '/a/ext1',
      shared: true,
    } as unknown as { code: string; url: string };
    const first = renderHeader();
    expect(await screen.findByTitle(/停止分享|Stop sharing/)).toBeInTheDocument();
    expect(screen.queryByTitle(/^(分享|Share)$/)).toBeNull();
    first.unmount();

    // A private file shows no entry at all.
    mockArtifactByPathResult.data = {
      code: 'ext2',
      url: '/a/ext2',
      shared: false,
    } as unknown as { code: string; url: string };
    const second = renderHeader();
    // The header renders for the same selected file; the stop entry is the
    // record's to show, and this one is not shared.
    expect(screen.queryByTitle(/停止分享|Stop sharing/)).toBeNull();
    second.unmount();
  });

  it('preserves owner file-grant, HTML open-in-new-tab, and PDF export when owner views sibling workspace file read-only', async () => {
    const queryClient = createTestQueryClient();
    mockGrantResult.data = { prefix: '/api/v1/wsfiles/sig-owner/ws-sibling', expiresAt: Date.now() + 60_000 };
    mockArtifactByPathResult.data = { code: 'share-sibling-html', url: '/a/share-sibling-html' };

    const { result: panelResult } = renderHookWithProviders(
      () =>
        usePanelFiles({
          isHome: true,
          workspaceId: 'ws-home',
          workspaceName: 'Home',
          includeSystem: false,
          readOnly: false,
        }),
      { queryClient },
    );
    act(() => {
      panelResult.current.setOverride('ws-sibling');
    });
    expect(panelResult.current.panelAccess.readOnly).toBe(true);
    expect(panelResult.current.panelAccess.teamReadOnly).toBe(false);
    // The sibling access the panel hands the header: read-only, not a
    // teammate's mirror — served under its own grant like the owner's.
    const siblingAccess: PanelAccess = { kind: 'readOnly' };

    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(new Response(new Blob(['%PDF-1.4']), { status: 200 }));
    const createObjectUrlSpy = vi
      .spyOn(URL, 'createObjectURL')
      .mockReturnValue('blob:http://localhost/report.pdf');
    const revokeObjectUrlSpy = vi
      .spyOn(URL, 'revokeObjectURL')
      .mockImplementation(() => {});

    try {
      renderWithProviders(
        <div>
          <HtmlViewer
            content="<html><body><h1>Owner Sibling Report</h1></body></html>"
            fileName="report.html"
            workspaceId="ws-sibling"
            filePath="results/report.html"
            teamReadOnly={panelResult.current.panelAccess.teamReadOnly}
          />
          <FileHeaderActions
            selectedFile="results/report.html"
            isEditing={false}
            workspaceId="ws-sibling"
            fileContent="<html><body><h1>Owner Sibling Report</h1></body></html>"
            fileMime="text/html"
            canEdit={false}
            onStartEdit={vi.fn()}
            onOpenExportModal={vi.fn()}
            triggerDownloadFn={vi.fn(() => Promise.resolve())}
            canDownload={true}
            readFileFullFn={vi.fn(() => Promise.resolve({ content: '' }))}
            access={siblingAccess}
            editorRef={{ current: null }}
            canUndo={false}
            canRedo={false}
            hasUnsavedChanges={false}
            showDiff={false}
            setShowDiff={vi.fn()}
            isSaving={false}
            saveError={null}
            onSave={vi.fn()}
            onCancelEdit={vi.fn()}
          />
        </div>,
        { queryClient },
      );

      // Owner viewing sibling workspace file still requests the grant, and
      // its published record is looked up (never made) for the /a/ page.
      expect(mockGrant).toHaveBeenCalledWith('ws-sibling');
      expect(mockArtifactByPath).toHaveBeenCalledWith('ws-sibling');
      expect(mockOwnedArtifact).toHaveBeenCalledWith(null, { kind: 'file', path: 'results/report.html' });

      // HTML open-in-new-tab button is rendered and opens the record's page
      const openNewTabBtn = screen.getByTitle(/new tab|新标签/i);
      fireEvent.click(openNewTabBtn);
      expect(openSpy).toHaveBeenCalledWith(
        expect.stringContaining('/a/share-sibling-html'),
        '_blank',
        'noopener,noreferrer',
      );

      // Trigger Save as PDF (handleExportHtmlPdf -> exportServedPdf) and assert PDF export succeeds via grant URL
      const savePdfBtn = screen.getByRole('button', { name: /save as pdf|导出为 pdf/i });
      fireEvent.click(savePdfBtn);
      await waitFor(() => {
        expect(fetchSpy).toHaveBeenCalledWith(
          '/api/v1/wsfiles/sig-owner/ws-sibling/results/report.html?format=pdf',
          expect.objectContaining({ signal: expect.any(AbortSignal) }),
        );
      });
      expect(createObjectUrlSpy).toHaveBeenCalledTimes(1);
      expect(revokeObjectUrlSpy).toHaveBeenCalledWith('blob:http://localhost/report.pdf');
    } finally {
      openSpy.mockRestore();
      fetchSpy.mockRestore();
      createObjectUrlSpy.mockRestore();
      revokeObjectUrlSpy.mockRestore();
    }
  });

  it('calls previews.open when owner opens an app preview from a sibling workspace', () => {
    const queryClient = createTestQueryClient();
    const { result: panelResult } = renderHookWithProviders(
      () =>
        usePanelFiles({
          isHome: true,
          workspaceId: 'ws-home',
          workspaceName: 'Home',
          includeSystem: false,
          readOnly: false,
        }),
      { queryClient },
    );
    act(() => {
      panelResult.current.setOverride('ws-sibling');
    });
    expect(panelResult.current.panelAccess.readOnly).toBe(true);
    expect(panelResult.current.panelAccess.teamReadOnly).toBe(false);
    // The sibling access the panel hands the header: read-only, not a
    // teammate's mirror — served under its own grant like the owner's.
    const siblingAccess: PanelAccess = { kind: 'readOnly' };

    const openPreviewTab = vi.fn();
    const openPreviewApi = vi.fn();
    const registerPreviewApi = vi.fn();
    const ensurePreviewApi = vi.fn();
    const onTargetHandled = vi.fn();
    const previewTarget = {
      kind: 'preview' as const,
      port: 8080,
      title: 'Sibling App',
      command: 'python app.py',
      seq: 1,
    };

    renderHookWithProviders(() =>
      usePanelTarget({
        target: previewTarget,
        tabs: { openPreview: openPreviewTab } as any,
        previews: { open: openPreviewApi } as any,
        openFileRef: vi.fn() as any,
        cancelPending: vi.fn(),
        clearSearch: vi.fn(),
        setTreeOpen: vi.fn(),
        setScopeDir: vi.fn(),
        onTargetHandled,
        teamReadOnly: panelResult.current.panelAccess.teamReadOnly,
        drive: false,
      }),
    );

    expect(openPreviewTab).toHaveBeenCalledWith(previewTarget);
    expect(openPreviewApi).toHaveBeenCalledWith(previewTarget);
    expect(onTargetHandled).toHaveBeenCalledWith(1);

    renderWithProviders(
      <PreviewPanes
        tabs={[{ id: 'preview:8080', kind: 'preview', port: 8080, title: 'Sibling App' }]}
        activeId="preview:8080"
        previews={{
          previews: [],
          byPort: new Map(),
          register: registerPreviewApi,
          ensure: ensurePreviewApi,
          open: openPreviewApi,
          refresh: vi.fn(),
        }}
        teamReadOnly={panelResult.current.panelAccess.teamReadOnly}
      />,
    );
    expect(registerPreviewApi).toHaveBeenCalledWith({
      port: 8080,
      title: 'Sibling App',
      path: undefined,
      command: undefined,
    });
    expect(ensurePreviewApi).toHaveBeenCalledWith(8080);
  });

  it('does not send POST /seen in colleague mode or before workspace ownership is confirmed', () => {
    const focusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    onTestFinished(() => focusSpy.mockRestore());
    applySnapshot({
      as_of_seq: 10,
      oldest_included_unseen_seq: 0,
      live: [],
      unseen: [
        {
          thread_id: 'th-colleague',
          workspace_id: 'ws-richard-1',
          status: 'completed',
          run_id: 'run-1',
          run_seq: 5,
          last_seen_run_seq: 0,
        },
      ],
    });

    let canMarkSeen = false;
    // 1. Ownership not yet confirmed or colleague mode (canMarkSeen: false) -> no POST /seen
    const { rerender } = renderHookWithProviders(() =>
      useActiveThreadPublisher('th-colleague', { canMarkSeen }),
    );
    expect(mockApiPost).not.toHaveBeenCalled();

    // 2. Once ownership is confirmed (canMarkSeen: true) -> POST /seen is sent
    canMarkSeen = true;
    rerender();
    expect(mockApiPost).toHaveBeenCalledWith(
      '/api/v1/threads/th-colleague/seen',
      { run_id: 'run-1' },
    );
  });

  it('does not start, register, or refresh preview sandbox in colleague teamReadOnly mode', () => {
    const openPreviewTab = vi.fn();
    const openPreviewApi = vi.fn();
    const ensurePreviewApi = vi.fn();
    const registerPreviewApi = vi.fn();
    const refreshPreviewApi = vi.fn();
    const onTargetHandled = vi.fn();

    renderHookWithProviders(() =>
      usePanelTarget({
        target: { kind: 'preview', port: 8080, title: 'App', seq: 1 },
        tabs: { openPreview: openPreviewTab } as any,
        previews: { open: openPreviewApi } as any,
        openFileRef: vi.fn() as any,
        cancelPending: vi.fn(),
        clearSearch: vi.fn(),
        setTreeOpen: vi.fn(),
        setScopeDir: vi.fn(),
        onTargetHandled,
        teamReadOnly: true,
        drive: false,
      }),
    );

    expect(openPreviewTab).not.toHaveBeenCalled();
    expect(openPreviewApi).not.toHaveBeenCalled();
    expect(onTargetHandled).toHaveBeenCalledWith(1);

    renderWithProviders(
      <div>
        <PreviewCrumbs
          entry={{ port: 8080, title: 'App', url: '', loading: false, reloadToken: 0 }}
          onRefresh={refreshPreviewApi}
          refreshDisabled={true}
          workspaceId={null}
        />
        <PreviewPanes
          tabs={[{ id: 'preview:8080', kind: 'preview', port: 8080, title: 'App' }]}
          activeId="preview:8080"
          previews={{
            previews: [],
            byPort: new Map(),
            register: registerPreviewApi,
            ensure: ensurePreviewApi,
            open: openPreviewApi,
            refresh: refreshPreviewApi,
          }}
          teamReadOnly={true}
        />
      </div>,
    );
    expect(registerPreviewApi).not.toHaveBeenCalled();
    expect(ensurePreviewApi).not.toHaveBeenCalled();

    // Refresh button in PreviewCrumbs is disabled and does not call refresh
    const reloadBtn = screen.getByRole('button', { name: /reload app|刷新|重新加载/i });
    expect(reloadBtn).toBeDisabled();
    fireEvent.click(reloadBtn);
    expect(refreshPreviewApi).not.toHaveBeenCalled();

    // Preview request layer (usePreviews) blocks register/open/ensure/refresh in teamReadOnly mode
    mockApiPost.mockClear();
    const { result: previewsResult } = renderHookWithProviders(() =>
      usePreviews('ws-richard-1', { teamReadOnly: true }),
    );
    act(() => {
      previewsResult.current.register({ port: 8080, title: 'App', command: 'python app.py' });
      previewsResult.current.open({ port: 8080, title: 'App', command: 'python app.py' });
      previewsResult.current.ensure(8080);
      previewsResult.current.refresh(8080);
    });
    expect(previewsResult.current.byPort.size).toBe(0);
    expect(mockApiPost).not.toHaveBeenCalled();
  });

  it('blocks personal Drive target and hides Add to Memo in colleague teamReadOnly mode and while ownership is loading', async () => {
    const openDriveTab = vi.fn();
    const onTargetHandled = vi.fn();

    // 1. Target routing (usePanelTarget) ignores personal Drive target in teamReadOnly mode
    renderHookWithProviders(() =>
      usePanelTarget({
        target: { kind: 'drive', loc: { file: 'memo.md' }, seq: 2 },
        tabs: { openDrive: openDriveTab } as any,
        previews: {} as any,
        openFileRef: vi.fn() as any,
        cancelPending: vi.fn(),
        clearSearch: vi.fn(),
        setTreeOpen: vi.fn(),
        setScopeDir: vi.fn(),
        onTargetHandled,
        teamReadOnly: true,
        drive: false,
      }),
    );
    expect(openDriveTab).not.toHaveBeenCalled();
    expect(onTargetHandled).toHaveBeenCalledWith(2);

    // 2. File right-click context menu hides "Add to Memo" in colleague teamReadOnly mode
    const { unmount: unmountPanel } = renderWithProviders(
      <FilePanel
        workspaceId="ws-richard-1"
        onClose={vi.fn()}
        files={['nvda_memo.md']}
        readOnly={true}
        teamReadOnly={true}
      />,
    );
    const fileItem = await screen.findByText('nvda_memo.md');
    fireEvent.contextMenu(fileItem);
    expect(screen.getByRole('menu')).toBeInTheDocument();
    expect(screen.queryByRole('menuitem', { name: /memo|备忘录/i })).toBeNull();
    unmountPanel();

    // 4. ?file=.agents/user/memo/memo.md deep link while workspace ownership is loading does not open MemoPanel
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.workspaces.team(), { members: [] });
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });
    // Workspace row is deliberately unset (loading state -> useTeamReadOnly fails closed to true)
    const { unmount: unmountChat } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/chat/t/th-1?file=.agents/user/memo/memo.md']}>
          <ChatView
            workspaceId="ws-loading-colleague"
            threadId="th-1"
            onBack={vi.fn()}
            workspaceName="Loading Workspace"
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.queryByRole('tab', { name: /memo|备忘录/i })).toBeNull();
    unmountChat();
  });

  it('renders real ChatView and real MessageList in read-only mode without interactive HITL buttons, auto-send, or subagent stop', () => {
    vi.useFakeTimers();
    try {
      const queryClient = createTestQueryClient();
      queryClient.setQueryData(queryKeys.workspaces.team(), SAMPLE_TEAM_RESPONSE);
      queryClient.setQueryData(queryKeys.user.me(), {
        user_id: 'u-chao',
        email: 'chao.yu@dalton.test',
        name: 'Chao Yu',
      });
      queryClient.setQueryData(workspaceDetailQuery('ws-richard-1').queryKey, {
        workspace_id: 'ws-richard-1',
        user_id: 'u-richard',
        name: 'NVDA Deep Dive',
        status: 'running',
        is_home: false,
        can_write: false,
      });

      mockMessages.current = [
        {
          id: 'msg-user-1',
          role: 'user',
          content: 'Analyze NVDA and AMD',
          contentSegments: [{ type: 'text', content: 'Analyze NVDA and AMD', order: 0 }],
          turnIndex: 0,
          timestamp: new Date('2026-04-20T12:00:00Z'),
        } as unknown as ChatMessage,
        {
          id: 'msg-asst-1',
          role: 'assistant',
          content: 'Please review the following items:',
          contentSegments: [
            { type: 'text', content: 'Please review the following items:', order: 0 },
            { type: 'user_question', questionId: 'q-1', order: 1 },
            { type: 'create_workspace', proposalId: 'cw-1', order: 2 },
            { type: 'delegate_to_analyst', proposalId: 'ptc-1', order: 3 },
          ],
          userQuestions: {
            'q-1': {
              interruptId: 'int-q-1',
              question: 'Which valuation multiple should we prioritize?',
              options: ['Forward P/E', 'EV/EBITDA'],
              allow_multiple: false,
              status: 'pending',
            },
          },
          workspaceProposals: {
            'cw-1': {
              interruptId: 'int-cw-1',
              workspace_name: 'AMD Competitor Study',
              workspace_description: 'Deep dive on MI350',
              status: 'pending',
            },
          },
          analystProposals: {
            'ptc-1': {
              interruptId: 'int-ptc-1',
              action_type: 'delegate_to_analyst',
              workspace_name: 'AMD Competitor Study',
              question: 'Build AMD DCF model',
              report_back: true,
              status: 'pending',
            },
          },
          turnIndex: 0,
          timestamp: new Date('2026-04-20T12:01:00Z'),
        } as unknown as ChatMessage,
      ];

      capturedWorkflowOnStop.current = undefined;

      const { unmount } = render(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter
            initialEntries={[
              {
                pathname: '/chat/t/th-1',
                state: { initialMessage: 'Should not auto-send in read-only mode' },
              },
            ]}
          >
            <ChatView
              workspaceId="ws-richard-1"
              threadId="th-1"
              initialTaskId="wf-1"
              onBack={vi.fn()}
              workspaceName="NVDA Deep Dive"
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );

      // Advance past the 100ms initialMessage timer before asserting auto-send did not fire
      act(() => {
        vi.advanceTimersByTime(150);
      });
      expect(mockSendMessage).not.toHaveBeenCalled();

      // Banner and disabled composer are rendered when access is lost
      expect(screen.getByTestId('colleague-workspace-banner')).toBeInTheDocument();
      expect(screen.getByTestId('unavailable-workspace-composer')).toBeInTheDocument();
      // Subagent/workflow stop callback is undefined in read-only mode
      expect(screen.getByTestId('mock-workflow-run-detail')).toBeInTheDocument();
      expect(capturedWorkflowOnStop.current).toBeUndefined();
      expect(screen.queryByTestId('workflow-stop-btn')).toBeNull();
      unmount();

      // Render main agent view with real MessageList / MessageContentSegments
      renderWithProviders(
        <ChatView
          workspaceId="ws-richard-1"
          threadId="th-1"
          onBack={vi.fn()}
          workspaceName="NVDA Deep Dive"
        />,
        { queryClient },
      );

      // Card contents are visible in read-only mode
      expect(screen.getByText('Which valuation multiple should we prioritize?')).toBeInTheDocument();
      expect(screen.getByText('Forward P/E')).toBeInTheDocument();
      expect(screen.getByText('EV/EBITDA')).toBeInTheDocument();
      expect(screen.getAllByText('AMD Competitor Study').length).toBeGreaterThanOrEqual(1);
      expect(screen.getByText('Build AMD DCF model')).toBeInTheDocument();

      // Interactive HITL buttons / inputs (including "Always allow" that writes viewer prefs) are NOT rendered
      expect(screen.queryByPlaceholderText('Or type a custom answer...')).toBeNull();
      expect(screen.queryByRole('button', { name: /Skip/i })).toBeNull();
      expect(screen.queryByRole('switch')).toBeNull();
      expect(screen.queryByTitle(/alwaysApproveHint|Always allow|始终允许/i)).toBeNull();

      // Clicking an option in read-only UserQuestionCard does not trigger onAnswer
      fireEvent.click(screen.getByText('Forward P/E'));
      expect(mockAnswerQuestion).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('marks colleague workspace unavailable when access is lost (can_write: false)', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), {
      ...SAMPLE_INTERNAL_CREDS,
      caller_tier: 'external' as const,
    });
    queryClient.setQueryData(workspaceDetailQuery('ws-revoked').queryKey, {
      workspace_id: 'ws-revoked',
      user_id: 'u-richard',
      name: 'Revoked WS',
      status: 'running',
      is_home: false,
      can_write: false,
    });
    const { result } = renderHookWithProviders(() => useColleagueWorkspace('ws-revoked'), { queryClient });
    expect(result.current.isColleague).toBe(true);
    expect(result.current.accessLost).toBe(true);
    expect(result.current.isUnavailable).toBe(true);
  });

  it('supports binary useColleagueWorkspace (owner / colleague) and renders clean rows in TeamWorkspacesSection', async () => {
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    onTestFinished(async () => {
      await i18n.changeLanguage('en-US');
    });

    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);
    const teamWithShared: TeamWorkspacesResponse = {
      caller_tier: 'internal',
      members: [
        {
          user_id: 'u-richard',
          email: 'richard.lu@dalton.test',
          display_name: 'Richard Lu',
          workspaces: [
            {
              workspace_id: 'ws-shared-1',
              user_id: 'u-richard',
              owner_name: 'Richard Lu',
              owner_email: 'richard.lu@dalton.test',
              name: 'TSM Shared',
              status: 'running',
              shared: true,
            },
          ],
        },
      ],
    };
    queryClient.setQueryData(queryKeys.workspaces.team(), teamWithShared);
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });
    queryClient.setQueryData(workspaceDetailQuery('ws-own-1').queryKey, {
      workspace_id: 'ws-own-1',
      user_id: 'u-chao',
      name: 'My Own Workspace',
      status: 'running',
      is_home: false,
    });

    const { result: ownerRes } = renderHookWithProviders(
      () =>
        useColleagueWorkspace('ws-own-1', {
          user_id: 'u-chao',
          name: 'My Own Workspace',
        }),
      { queryClient },
    );
    expect(ownerRes.current.isColleague).toBe(false);
    expect(ownerRes.current.isUnavailable).toBe(false);

    queryClient.setQueryData(workspaceDetailQuery('ws-shared-1').queryKey, {
      workspace_id: 'ws-shared-1',
      user_id: 'u-richard',
      name: 'TSM Shared',
      status: 'running',
      is_home: false,
      can_write: true,
    });
    const { result: sharedRes } = renderHookWithProviders(() => useColleagueWorkspace('ws-shared-1'), {
      queryClient,
    });
    expect(sharedRes.current.isColleague).toBe(true);
    expect(sharedRes.current.isUnavailable).toBe(false);

    const { result: sharedPanelRes } = renderHookWithProviders(
      () =>
        usePanelFiles({
          isHome: false,
          workspaceId: 'ws-shared-1',
          workspaceName: 'TSM Shared',
          includeSystem: false,
          readOnly: sharedRes.current.isUnavailable,
          isColleague: sharedRes.current.isColleague,
        }),
      { queryClient },
    );
    expect(sharedPanelRes.current.panelAccess.readOnly).toBe(false);
    expect(sharedPanelRes.current.panelAccess.teamReadOnly).toBe(true);

    renderWithProviders(<TeamWorkspacesSection currentWorkspaceId="ws-shared-1" />, {
      queryClient,
    });
    fireEvent.click(screen.getByTestId('team-member-toggle-u-richard'));
    expect(screen.getByTestId('team-workspace-item-ws-shared-1')).toHaveTextContent('TSM Shared');
    expect(screen.queryByTestId('team-workspace-access-ws-shared-1')).toBeNull();
  });

  it('renders WorkspaceSharingModal via portal under document.body with token overlay, supports Esc/backdrop dismiss, and saves { shared }', async () => {
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    onTestFinished(async () => {
      await i18n.changeLanguage('en-US');
    });
    const wsId = '11111111-1111-4111-8111-111111111111';
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);
    queryClient.setQueryData(queryKeys.dalton.sharing(wsId), {
      workspace_id: wsId,
      shared: false,
      is_home: false,
      can_edit: true,
      can_edit_team_memory: true,
      owner_external: false,
      updated_by: 'u-chao',
      updated_at: '2026-04-20T12:00:00Z',
    });
    mockApiPut.mockResolvedValueOnce({
      data: {
        workspace_id: wsId,
        shared: true,
        is_home: false,
        can_edit: true,
        can_edit_team_memory: true,
        owner_external: false,
        updated_by: 'u-chao',
        updated_at: '2026-04-20T12:05:00Z',
      },
    });

    renderWithProviders(
      <div className="enter-fade-up" data-testid="transformed-header-wrapper">
        <WorkspaceSharingModal workspaceId={wsId} />
      </div>,
      { queryClient },
    );

    const control = screen.getByTestId('workspace-sharing-control');
    const trigger = screen.getByTestId('workspace-sharing-button');
    expect(trigger).toHaveTextContent('共享设置');
    fireEvent.click(trigger);

    const roleDialog = screen.getByRole('dialog');
    const dialog = screen.getByTestId('workspace-sharing-modal');
    expect(dialog).toBeInTheDocument();
    expect(control.contains(roleDialog)).toBe(false);
    const backdrop = roleDialog.parentElement as HTMLElement;
    expect(backdrop.parentElement?.parentElement).toBe(document.body);
    expect(backdrop.style.backgroundColor).toBe('var(--color-bg-overlay-strong)');

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(trigger);
    const reopenedBackdrop = screen.getByRole('dialog').parentElement as HTMLElement;
    fireEvent.mouseDown(reopenedBackdrop, { button: 0, clientX: 12, clientY: 12 });
    fireEvent.mouseUp(reopenedBackdrop, { button: 0, clientX: 12, clientY: 12 });
    fireEvent.click(reopenedBackdrop, { button: 0, clientX: 12, clientY: 12 });
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(trigger);
    const toggle = screen.getByTestId('workspace-sharing-switch');
    await waitFor(() => {
      expect(toggle).not.toBeDisabled();
    });
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(screen.getByTestId('sharing-save-btn'));

    await waitFor(() => {
      expect(mockApiPut).toHaveBeenCalledWith(
        `/api/v1/dalton/workspaces/${wsId}/sharing`,
        { shared: true },
      );
    });
  });

  it('renders dispatchedByBadge on ThreadCard and allows colleague/owner to continue threads in shared workspace', async () => {
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    onTestFinished(async () => {
      await i18n.changeLanguage('en-US');
    });

    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);
    queryClient.setQueryData(queryKeys.workspaces.team(), SAMPLE_TEAM_RESPONSE);
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-richard',
      email: 'richard.lu@dalton.test',
      name: 'Richard Lu',
    });
    queryClient.setQueryData(workspaceDetailQuery('ws-richard-1').queryKey, {
      workspace_id: 'ws-richard-1',
      user_id: 'u-richard',
      name: 'NVDA Deep Dive',
      status: 'running',
      is_home: false,
      can_write: true,
    });
    const { unmount: unmountCard } = renderWithProviders(
      <ThreadCard
        thread={{
          workspace_id: 'ws-richard-1',
          thread_id: 'th-1',
          title: 'Dispatched NVDA Valuation',
          dispatched_by: { user_id: 'u-chao', name: 'Chao Yu', channel: 'cos' },
        }}
        onClick={vi.fn()}
      />,
      { queryClient },
    );
    expect(screen.getByTestId('thread-dispatched-by-badge')).toHaveTextContent('由 Chao Yu 派发');
    unmountCard();

    renderWithProviders(
      <ChatView
        workspaceId="ws-richard-1"
        threadId="th-1"
        onBack={vi.fn()}
        workspaceName="NVDA Deep Dive"
      />,
      { queryClient },
    );

    expect(screen.queryByTestId('unavailable-workspace-composer')).toBeNull();
  });

  it('does not render team section when caller_tier is external', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), {
      ...SAMPLE_INTERNAL_CREDS,
      caller_tier: 'external',
      can_invite: false,
    });
    queryClient.setQueryData(queryKeys.workspaces.team(), {
      ...SAMPLE_TEAM_RESPONSE,
      caller_tier: 'external',
    });

    renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient,
    });

    expect(screen.queryByTestId('team-workspaces-section')).toBeNull();
  });

  it('does not render team section while the team query is still loading', () => {
    // Never-resolving GET keeps useQuery in the loading state (no caller_tier yet).
    mockApiGet.mockReturnValue(new Promise(() => {}));
    const queryClient = createTestQueryClient();

    renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient,
    });

    expect(screen.queryByTestId('team-workspaces-section')).toBeNull();
  });

  it('does not render team section when the team query fails', async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dalton/credentials/status') {
        return Promise.resolve({ data: SAMPLE_INTERNAL_CREDS });
      }
      if (url === '/api/v1/dalton/workspaces/team') {
        return Promise.reject(new Error('network down'));
      }
      return Promise.resolve({ data: {} });
    });
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), SAMPLE_INTERNAL_CREDS);

    renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient,
    });

    // Wait for React Query to actually settle into the error state
    // (`useTeamWorkspaces` has retry: false) before asserting on rendering.
    await waitFor(() => {
      expect(queryClient.getQueryState(queryKeys.workspaces.team())?.status).toBe(
        'error',
      );
    });
    expect(screen.queryByTestId('team-workspaces-section')).toBeNull();
  });

  it('hides sharing section for external owner workspaces', async () => {
    const externalCreds = {
      ...SAMPLE_INTERNAL_CREDS,
      caller_tier: 'external' as const,
      can_invite: false,
    };
    mockApiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dalton/credentials/status') {
        return Promise.resolve({ data: externalCreds });
      }
      return Promise.resolve({ data: SAMPLE_TEAM_RESPONSE });
    });
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.credentialsStatus(LOCAL_USER_ID), externalCreds);
    queryClient.setQueryData(queryKeys.dalton.sharing('ws-ext-1'), {
      workspace_id: 'ws-ext-1',
      shared: false,
      is_home: false,
      can_edit: false,
      can_edit_team_memory: false,
      owner_external: true,
      updated_by: null,
      updated_at: null,
    });

    renderWithProviders(<WorkspaceSharingModal workspaceId="ws-ext-1" />, {
      queryClient,
    });

    expect(screen.queryByTestId('workspace-sharing-button')).toBeNull();
    expect(screen.queryByTestId('workspace-sharing-section')).toBeNull();
  });

  it('keeps composer available when workspace owner views colleague thread in own workspace', async () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-richard',
      email: 'richard.lu@dalton.test',
      name: 'Richard Lu',
    });
    queryClient.setQueryData(workspaceDetailQuery('ws-richard-1').queryKey, {
      workspace_id: 'ws-richard-1',
      user_id: 'u-richard',
      name: 'NVDA Deep Dive',
      status: 'running',
      is_home: false,
      can_write: true,
    });
    renderWithProviders(
      <ChatView
        workspaceId="ws-richard-1"
        threadId="th-1"
        onBack={vi.fn()}
        workspaceName="NVDA Deep Dive"
      />,
      { queryClient },
    );

    expect(screen.queryByTestId('unavailable-workspace-composer')).toBeNull();
  });

  it('does not mark colleague thread as unseen in seedFromListRows when server returns unseen=false / is_read=true', () => {
    resetThreadLifecycle();
    seedFromListRows(
      [
        {
          thread_id: 'th-colleague-completed',
          workspace_id: 'ws-richard-1',
          title: 'Colleague Thread',
          thread_user_id: 'u-chao',
          workspace_owner_id: 'u-richard',
          run_status: 'completed',
          latest_run_id: 'run-colleague-1',
          latest_run_seq: 3,
          last_seen_run_seq: 3,
          unseen: false,
          is_read: true,
        },
        {
          thread_id: 'th-own-unseen',
          workspace_id: 'ws-richard-1',
          title: 'Own Unseen Thread',
          thread_user_id: 'u-richard',
          workspace_owner_id: 'u-richard',
          run_status: 'completed',
          latest_run_id: 'run-own-1',
          latest_run_seq: 2,
          last_seen_run_seq: 0,
          unseen: true,
          is_read: false,
        },
      ],
      'u-richard',
    );

    const { result: colleagueFlags } = renderHookWithProviders(() =>
      useThreadFlags('th-colleague-completed'),
    );
    expect(colleagueFlags.current.isUnseen).toBe(false);

    const { result: ownFlags } = renderHookWithProviders(() =>
      useThreadFlags('th-own-unseen'),
    );
    expect(ownFlags.current.isUnseen).toBe(true);
  });

  it('shows unseen orange dot when own running thread completes after list refresh, but not for colleague thread', () => {
    resetThreadLifecycle();
    seedFromListRows(
      [
        {
          thread_id: 'th-own-running',
          workspace_id: 'ws-richard-1',
          title: 'Own Running Thread',
          thread_user_id: 'u-richard',
          workspace_owner_id: 'u-richard',
          run_status: 'running',
          latest_run_id: 'run-own-live',
          latest_run_seq: 4,
          last_seen_run_seq: 0,
          unseen: false,
          is_read: true,
        },
        {
          thread_id: 'th-colleague-running',
          workspace_id: 'ws-richard-1',
          title: 'Colleague Running Thread',
          thread_user_id: 'u-chao',
          workspace_owner_id: 'u-richard',
          run_status: 'running',
          latest_run_id: 'run-colleague-live',
          latest_run_seq: 4,
          last_seen_run_seq: 0,
          unseen: false,
          is_read: true,
        },
      ],
      'u-richard',
    );

    act(() => {
      applyFeedEvent({
        type: 'run_settled',
        thread_id: 'th-own-running',
        run_id: 'run-own-live',
        run_seq: 4,
        status: 'completed',
      });
      applyFeedEvent({
        type: 'run_settled',
        thread_id: 'th-colleague-running',
        run_id: 'run-colleague-live',
        run_seq: 4,
        status: 'completed',
      });
    });

    const { result: ownFlags } = renderHookWithProviders(() =>
      useThreadFlags('th-own-running'),
    );
    expect(ownFlags.current.isUnseen).toBe(true);

    const { result: colleagueFlags } = renderHookWithProviders(() =>
      useThreadFlags('th-colleague-running'),
    );
    expect(colleagueFlags.current.isUnseen).toBe(false);
  });

  it('enables chat composer on a shared colleague workspace and disables it when access is lost', async () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), {
      user_id: 'u-chao',
      email: 'chao.yu@dalton.test',
      name: 'Chao Yu',
    });
    queryClient.setQueryData(queryKeys.workspaces.team(), {
      ...SAMPLE_TEAM_RESPONSE,
      members: [
        {
          user_id: 'u-richard',
          email: 'richard.lu@dalton.test',
          display_name: 'Richard Lu',
          workspaces: [
            {
              workspace_id: 'ws-shared-1',
              user_id: 'u-richard',
              owner_name: 'Richard Lu',
              owner_email: 'richard.lu@dalton.test',
              name: 'TSM Shared',
              status: 'running',
              shared: true,
            },
          ],
        },
      ],
    });
    queryClient.setQueryData(workspaceDetailQuery('ws-shared-1').queryKey, {
      workspace_id: 'ws-shared-1',
      user_id: 'u-richard',
      name: 'TSM Shared',
      status: 'running',
      is_home: false,
      can_write: true,
    });

    const { unmount: unmountShared } = renderWithProviders(
      <ChatView
        workspaceId="ws-shared-1"
        threadId="__default__"
        onBack={vi.fn()}
        workspaceName="TSM Shared"
      />,
      { queryClient },
    );
    expect(screen.queryByTestId('unavailable-workspace-composer')).toBeNull();
    unmountShared();

    queryClient.setQueryData(workspaceDetailQuery('ws-shared-1').queryKey, {
      workspace_id: 'ws-shared-1',
      user_id: 'u-richard',
      name: 'TSM Shared',
      status: 'running',
      is_home: false,
      can_write: false,
    });

    const { unmount: unmountRevoked } = renderWithProviders(
      <ChatView
        workspaceId="ws-shared-1"
        threadId="__default__"
        onBack={vi.fn()}
        workspaceName="TSM Shared"
      />,
      { queryClient },
    );
    expect(screen.getByTestId('unavailable-workspace-composer')).toBeInTheDocument();
    unmountRevoked();
  });

  it('shows distinct sidebar context-menu items across owner, creator colleague, bystander colleague, and external member identities', () => {
    const ownWs = {
      workspace_id: 'ws-richard-1',
      user_id: 'u-richard',
      name: 'NVDA Deep Dive',
      is_home: false,
      can_write: true,
    };
    const colleagueSharedWs = {
      workspace_id: 'ws-richard-1',
      user_id: 'u-richard',
      name: 'NVDA Deep Dive',
      is_home: false,
      can_write: true,
    };
    const ownerOwnThread = {
      thread_id: 'th-owner-own',
      workspace_id: 'ws-richard-1',
      title: 'Owner Analysis',
      thread_user_id: 'u-richard',
      workspace_owner_id: 'u-richard',
    };
    const colleagueDispatchedThread = {
      thread_id: 'th-colleague-dispatched',
      workspace_id: 'ws-richard-1',
      title: 'Chao Dispatched Question',
      thread_user_id: 'u-chao',
      workspace_owner_id: 'u-richard',
      dispatched_by: {
        user_id: 'u-chao',
        name: 'Chao Yu',
        channel: 'web',
      },
    };

    const baseCallbacks = {
      isCurrentThread: false,
      isExpanded: false,
      isMobile: false,
      onToggleThread: vi.fn(),
      onNavigateThread: vi.fn(),
      onSelectAgent: vi.fn(),
      onPinThread: vi.fn(),
      onArchiveThread: vi.fn(),
      onRenameThread: vi.fn(),
      onShareThread: vi.fn(),
      onDeleteThread: vi.fn(),
    };

    // 1. Owner on own thread -> full 7-item menu
    const { unmount: unmountOwnerOwn } = renderWithProviders(
      <ThreadTreeRow
        wsId="ws-richard-1"
        ws={ownWs}
        thread={ownerOwnThread}
        currentUserId="u-richard"
        callerTier="internal"
        {...baseCallbacks}
      />,
    );
    fireEvent.contextMenu(screen.getByText('Owner Analysis'));
    expect(screen.getByRole('menu')).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /pin to top|置顶/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /rename|重命名/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /^share…?$|^分享…?$/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /archive|归档/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /delete|删除/i })).toBeInTheDocument();
    unmountOwnerOwn();

    // 1b. Workspace owner on colleague-created thread in owner's workspace -> ALSO full menu (owner can rename/archive/delete)
    const { unmount: unmountOwnerForeign } = renderWithProviders(
      <ThreadTreeRow
        wsId="ws-richard-1"
        ws={ownWs}
        thread={colleagueDispatchedThread}
        currentUserId="u-richard"
        callerTier="internal"
        {...baseCallbacks}
      />,
    );
    fireEvent.contextMenu(screen.getByText('Chao Dispatched Question'));
    expect(screen.getByRole('menu')).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /rename|重命名/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /archive|归档/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /delete|删除/i })).toBeInTheDocument();
    unmountOwnerForeign();

    // 2. Creator colleague (u-chao) on own thread in shared colleague workspace -> mutate allowed, NO Share
    const { unmount: unmountDispatcher } = renderWithProviders(
      <ThreadTreeRow
        wsId="ws-richard-1"
        ws={colleagueSharedWs}
        thread={colleagueDispatchedThread}
        currentUserId="u-chao"
        callerTier="internal"
        {...baseCallbacks}
      />,
    );
    fireEvent.contextMenu(screen.getByText('Chao Dispatched Question'));
    expect(screen.getByRole('menuitem', { name: /rename|重命名/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /archive|归档/i })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: /delete|删除/i })).toBeInTheDocument();
    expect(screen.queryByRole('menuitem', { name: /^share…?$|^分享…?$/i })).toBeNull();
    unmountDispatcher();

    // 3. Bystander colleague (u-rex) on someone else's thread -> read-only menu (Open + Copy link only)
    const { unmount: unmountBystander } = renderWithProviders(
      <ThreadTreeRow
        wsId="ws-richard-1"
        ws={colleagueSharedWs}
        thread={colleagueDispatchedThread}
        currentUserId="u-rex"
        callerTier="internal"
        {...baseCallbacks}
      />,
    );
    fireEvent.contextMenu(screen.getByText('Chao Dispatched Question'));
    expect(screen.getByRole('menuitem', { name: /copy link|复制链接/i })).toBeInTheDocument();
    expect(screen.queryByRole('menuitem', { name: /rename|重命名/i })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: /delete|删除/i })).toBeNull();
    unmountBystander();

    // 4. External member -> strictly isolated
    const navSpy = vi.fn();
    const { unmount: unmountExternal } = renderWithProviders(
      <ThreadTreeRow
        wsId="ws-richard-1"
        ws={colleagueSharedWs}
        thread={colleagueDispatchedThread}
        currentUserId="u-ext"
        callerTier="external"
        {...baseCallbacks}
        onNavigateThread={navSpy}
      />,
    );
    fireEvent.contextMenu(screen.getByText('Chao Dispatched Question'));
    expect(screen.queryByRole('menu')).toBeNull();
    fireEvent.click(screen.getByText('Chao Dispatched Question'));
    expect(navSpy).not.toHaveBeenCalled();
    unmountExternal();

    expect(
      resolveNavWorkspacePermissions(ownWs, { currentUserId: 'u-richard', callerTier: 'internal' }),
    ).toEqual({
      isColleagueWorkspace: false,
      isIsolatedExternal: false,
      canManageWorkspace: true,
      canCreateThread: true,
    });
    expect(
      resolveNavWorkspacePermissions(colleagueSharedWs, { currentUserId: 'u-chao', callerTier: 'internal' }),
    ).toEqual({
      isColleagueWorkspace: true,
      isIsolatedExternal: false,
      canManageWorkspace: false,
      canCreateThread: true,
    });
    expect(
      resolveNavWorkspacePermissions(colleagueSharedWs, { currentUserId: 'u-ext', callerTier: 'external' }),
    ).toEqual({
      isColleagueWorkspace: true,
      isIsolatedExternal: true,
      canManageWorkspace: false,
      canCreateThread: false,
    });
    expect(
      resolveNavThreadPermissions(colleagueDispatchedThread, ownWs, {
        currentUserId: 'u-richard',
        callerTier: 'internal',
      }),
    ).toMatchObject({ canMutateThread: true, canShareThread: true, canCopyOrOpen: true });
    expect(
      resolveNavThreadPermissions(colleagueDispatchedThread, colleagueSharedWs, {
        currentUserId: 'u-chao',
        callerTier: 'internal',
      }),
    ).toMatchObject({ canMutateThread: true, canShareThread: false, canCopyOrOpen: true });
    expect(
      resolveNavThreadPermissions(colleagueDispatchedThread, colleagueSharedWs, {
        currentUserId: 'u-rex',
        callerTier: 'internal',
      }),
    ).toMatchObject({ canMutateThread: false, canShareThread: false, canCopyOrOpen: true });
    expect(
      resolveNavThreadPermissions(colleagueDispatchedThread, colleagueSharedWs, {
        currentUserId: 'u-ext',
        callerTier: 'external',
      }),
    ).toMatchObject({ canMutateThread: false, canShareThread: false, canCopyOrOpen: false });

    const { unmount: unmountWsColleague } = renderWithProviders(
      <WorkspaceTreeRow
        ws={colleagueSharedWs}
        isExpanded={false}
        isCurrent={false}
        isMobile={false}
        dragDisabled={false}
        currentUserId="u-chao"
        callerTier="internal"
        wsActions={{ openDuplicate: vi.fn(), openMove: vi.fn(), openDelete: vi.fn() }}
        rename={{
          active: false,
          value: '',
          inputRef: { current: null },
          onChange: vi.fn(),
          onCommit: vi.fn(),
          onCancel: vi.fn(),
          onStart: vi.fn(),
          enabled: true,
        }}
        onToggleWorkspace={vi.fn()}
        onNavigateThread={vi.fn()}
        onPinWorkspace={vi.fn()}
        onNewThread={vi.fn()}
      />,
    );
    fireEvent.contextMenu(screen.getByText('NVDA Deep Dive'));
    expect(screen.queryByRole('menu')).toBeNull();
    unmountWsColleague();
  });

  it('gates TeamWorkspacesSection visibility and /workspaces/team query on colleague_sharing capability and internal identity', async () => {
    const internalCreds = {
      sharing: 'team',
      enabled: true,
      caller_tier: 'internal',
      colleague_sharing_enabled: true,
      auth_mode: 'local',
      is_pm: false,
      can_disconnect: false,
      can_invite: true,
    };

    // 1. Core profile: capabilities loaded without colleague_sharing -> section hidden and /workspaces/team skipped.
    mockApiGet.mockReset();
    mockApiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dalton/credentials/status') {
        return Promise.resolve({ data: internalCreds });
      }
      if (url === '/api/v1/dalton/workspaces/team') {
        return Promise.resolve({ data: SAMPLE_TEAM_RESPONSE });
      }
      return Promise.resolve({ data: { profile: 'core', capabilities: [] } });
    });
    const coreClient = createTestQueryClient();
    coreClient.setQueryData(queryKeys.dalton.capabilities(), {
      profile: 'core',
      capabilities: [],
      ticker_logos: false,
    });
    const coreView = renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient: coreClient,
    });
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/v1/dalton/credentials/status',
        expect.anything(),
      );
    });
    expect(mockApiGet).not.toHaveBeenCalledWith('/api/v1/dalton/workspaces/team');
    expect(screen.queryByTestId('team-workspaces-section')).toBeNull();
    coreView.unmount();

    // 2. Capabilities include colleague_sharing + internal caller -> section renders normally, query sent.
    mockApiGet.mockClear();
    mockApiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dalton/credentials/status') {
        return Promise.resolve({ data: internalCreds });
      }
      if (url === '/api/v1/dalton/workspaces/team') {
        return Promise.resolve({ data: SAMPLE_TEAM_RESPONSE });
      }
      return Promise.resolve({ data: { profile: 'everflow', capabilities: ['colleague_sharing'] } });
    });
    const enabledClient = createTestQueryClient();
    enabledClient.setQueryData(queryKeys.dalton.capabilities(), {
      profile: 'everflow',
      capabilities: ['colleague_sharing'],
      ticker_logos: true,
    });
    const enabledView = renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient: enabledClient,
    });
    expect(await screen.findByTestId('team-workspaces-section')).toBeInTheDocument();
    expect(mockApiGet).toHaveBeenCalledWith('/api/v1/dalton/workspaces/team');
    enabledView.unmount();

    // 3. Everflow build with capabilities still pending + internal caller -> section renders on first paint, query sent.
    mockApiGet.mockClear();
    mockApiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dalton/capabilities') {
        return new Promise(() => {});
      }
      if (url === '/api/v1/dalton/credentials/status') {
        return Promise.resolve({ data: internalCreds });
      }
      if (url === '/api/v1/dalton/workspaces/team') {
        return Promise.resolve({ data: SAMPLE_TEAM_RESPONSE });
      }
      return Promise.resolve({ data: {} });
    });
    const pendingClient = createTestQueryClient();
    const pendingView = renderWithProviders(<TeamWorkspacesSection currentWorkspaceId={null} />, {
      queryClient: pendingClient,
    });
    expect(await screen.findByTestId('team-workspaces-section')).toBeInTheDocument();
    expect(mockApiGet).toHaveBeenCalledWith('/api/v1/dalton/workspaces/team');
    pendingView.unmount();
  });

  it('starts no background queries in useColleagueWorkspace or useTeamWorkspaces when inactive', () => {
    mockApiGet.mockClear();

    // 1. workspaceId is null under Dalton auth -> no capabilities, credentials, or team fetches.
    const qcNoWs = createTestQueryClient();
    const noWsView = renderHookWithProviders(() => useColleagueWorkspace(null, null), {
      queryClient: qcNoWs,
    });
    expect(noWsView.result.current.isColleague).toBe(false);
    expect(noWsView.result.current.isUnavailable).toBe(false);
    expect(qcNoWs.isFetching()).toBe(0);
    expect(mockApiGet).not.toHaveBeenCalled();
    noWsView.unmount();

    // 2. isDaltonAuth is false with a workspaceId -> no capabilities, credentials, or team fetches.
    mockDaltonAuth.isDaltonAuth = false;
    const qcNoAuth = createTestQueryClient();
    const noAuthView = renderHookWithProviders(() => useColleagueWorkspace('ws-1', null), {
      queryClient: qcNoAuth,
    });
    expect(noAuthView.result.current.isColleague).toBe(false);
    expect(noAuthView.result.current.isUnavailable).toBe(false);
    expect(qcNoAuth.isFetching()).toBe(0);
    expect(mockApiGet).not.toHaveBeenCalled();
    noAuthView.unmount();

    // 3. useTeamWorkspaces(false) -> no capabilities, credentials, or team fetches.
    mockDaltonAuth.isDaltonAuth = true;
    const qcDisabled = createTestQueryClient();
    const disabledView = renderHookWithProviders(() => useTeamWorkspaces(false), {
      queryClient: qcDisabled,
    });
    expect(qcDisabled.isFetching()).toBe(0);
    expect(mockApiGet).not.toHaveBeenCalled();
    disabledView.unmount();
  });
});
