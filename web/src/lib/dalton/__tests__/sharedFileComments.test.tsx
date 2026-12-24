/**
 * Tests for shared-file colleague comments: API helpers, request_key retry,
 * polling, preference persistence, model selection gating, permissions,
 * loss of access (403/404), working state, and empty member names.
 */
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React, { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { toast } from '@/components/ui/use-toast';
import { queryKeys } from '@/lib/queryKeys';
import { renderWithProviders } from '@/test/utils';
import type { SharedPublicFileMetadata } from '@/pages/SharedChat/api';
import { CommentCard } from '@/pages/ChatAgent/components/viewers/html/comments/CommentCard';
import { CommentLayerContext } from '@/pages/ChatAgent/components/viewers/html/comments/commentLayerContext';
import { useProvidedCommentStore } from '@/pages/ChatAgent/components/viewers/html/comments/commentStore';
import { useCommentSurface } from '@/pages/ChatAgent/components/viewers/html/comments/commentSurface';
import type { ArtifactCommentMessage } from '@/types/api';
import {
  isExcelPath,
  sharedFileSupportsComments,
} from '@/components/dalton/sharedComments/sharedFileCommentSupport';
import {
  createRequestKeyTracker,
  removeSharedFileComment,
  SHARED_COMMENTS_POLL_MS,
  SHARED_COMMENTS_WORKING_POLL_MS,
  sharedCommentsRefetchInterval,
  upsertSharedFileComment,
  type SharedFileComment,
  type SharedFileCommentListResponse,
} from '../sharedFileCommentsApi';

const commentGetCalls = () =>
  mockApi.get.mock.calls.filter(([url]) => String(url).includes('/api/v1/dalton/shared-files/') && String(url).includes('/comments'));

const mockApi = vi.hoisted(() => ({
  defaults: { baseURL: '' },
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

const mockState = vi.hoisted(() => ({
  userId: 'user-1',
  forAgentLoaded: true,
  forAgentValue: false,
  forAgentWrite: vi.fn(async (_next: boolean) => ({ status: 'saved', value: true })),
  modelLoaded: true,
  modelValue: null as { model_name: string; reasoning_effort: string | null } | null,
  modelsLoading: false,
  groups: [
    {
      id: 'openai',
      label: 'OpenAI',
      connections: [{ id: 'conn-1', models: ['gpt-5'] }],
    },
  ],
  metadata: {
    'gpt-5': { provider: 'openai', reasoning_efforts: ['low', 'medium'], display_name: 'GPT-5' },
  } as Record<string, unknown>,
  rowStatus: () => ({}),
}));

vi.mock('@/api/client', () => ({ api: mockApi }));

vi.mock('@/components/ui/use-toast', () => ({ toast: vi.fn() }));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ userId: mockState.userId, isInitialized: true }),
}));

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: { user_id: mockState.userId } }),
}));

vi.mock('@/hooks/usePreferenceKey', () => ({
  usePreferenceKey: (key: string) => {
    if (key === 'shared_comment_for_agent') {
      return {
        value: mockState.forAgentValue,
        isLoaded: mockState.forAgentLoaded,
        write: async (update: (latest: boolean) => { next: boolean }) => {
          const outcome = update(mockState.forAgentValue);
          mockState.forAgentValue = outcome.next;
          return mockState.forAgentWrite(outcome.next);
        },
      };
    }
    return {
      value: mockState.modelValue,
      isLoaded: mockState.modelLoaded,
      write: vi.fn(),
    };
  },
}));

vi.mock('@/hooks/useModelPickerOptions', () => ({
  useModelPickerOptions: () => ({
    defaultModel: null,
    validModelNames: new Set(Object.keys(mockState.metadata)),
    isLoading: mockState.modelsLoading,
    list: {
      groups: mockState.groups,
      metadata: mockState.metadata,
      rawMetadata: mockState.metadata,
      seriesCatalog: [],
      selectableSeries: [],
      customModels: [],
      rowStatus: mockState.rowStatus,
    },
  }),
}));

vi.mock('@/lib/threadLifecycle/store', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useThreadFlags: () => ({ isRunning: false, status: 'idle' }),
}));

import SharedFileCommentsShell from '@/components/dalton/sharedComments/SharedFileCommentsShell';

const ARTIFACT_ID = 'art-123';

function makeMeta(path = 'report.html'): SharedPublicFileMetadata {
  return {
    kind: 'file',
    access: 'public',
    artifact_id: ARTIFACT_ID,
    name: path,
    path,
    title: null,
    seq: 1,
    frame_base: '/api/v1/dalton/monitors/g/d1/',
    isolated: false,
    expires_in: 3600,
    can_comment: true,
  };
}

function makeMessage(overrides: Partial<ArtifactCommentMessage> = {}): ArtifactCommentMessage {
  return {
    message_id: 'm-1',
    seq: 1,
    author: 'user',
    body: 'Check Q3 margin',
    sent_at: null,
    request_key: null,
    thread_id: null,
    written_by: 'user-2',
    written_by_name: 'Alice',
    created_at: '2026-12-24T10:00:00Z',
    ...overrides,
  };
}

function makeComment(overrides: Partial<SharedFileComment> = {}): SharedFileComment {
  return {
    comment_id: 'c-1',
    artifact_id: ARTIFACT_ID,
    number: 1,
    kind: 'file',
    path: 'report.html',
    file_sha256: null,
    title: null,
    anchor: { kind: 'text', quote: 'margin' },
    status: 'open',
    delivery: 'note',
    thread_id: null,
    thread_title: null,
    thread_archived: false,
    created_at: '2026-12-24T10:00:00Z',
    updated_at: '2026-12-24T10:00:00Z',
    resolved_at: null,
    read_through: 0,
    unread: 0,
    messages: [makeMessage()],
    version_seq: 1,
    created_by_name: 'Alice',
    can_edit_message_id: null,
    can_resolve: false,
    can_delete: false,
    agent_working: false,
    ...overrides,
  };
}

function httpError(status: number, code: string, message: string) {
  return Object.assign(new Error(message), {
    response: { status, data: { detail: { code, message } } },
  });
}

function DraftAndCardsHarness({
  replyMode = false,
  onReplyTarget,
}: {
  replyMode?: boolean;
  onReplyTarget?: SharedFileComment;
}) {
  const store = useProvidedCommentStore()!;
  const surface = useCommentSurface();
  const stored = store.useComments({ workspaceId: ARTIFACT_ID, path: 'report.html', ensure: false, others: null });
  const sending = store.useSending({
    workspaceId: ARTIFACT_ID,
    path: 'report.html',
    draftPath: 'report.html',
    ui: {} as never,
    to: null,
    onTo: () => {},
  });
  const [value, setValue] = useState('');
  const [forAgent, setForAgent] = useState<boolean>(surface.defaultForAgent ?? false);
  const calls = sending.calls!;
  const Composer = calls.Composer;

  return (
    <div>
      <div data-testid="default-for-agent">{String(surface.defaultForAgent)}</div>
      <div data-testid="comment-count">{stored.comments?.length ?? -1}</div>
      {replyMode ? (
        <Composer
          value={value}
          onChange={setValue}
          placeholder="Reply"
          replyTo={onReplyTarget ?? null}
          mode={{ kind: 'reply' }}
          onSubmit={async (call) => {
            if (onReplyTarget) await calls.reply?.(onReplyTarget, call);
            else await calls.create({ path: 'report.html', anchor: { kind: 'text', quote: 'margin' } }, call);
            setValue('');
          }}
        />
      ) : (
        <Composer
          value={value}
          onChange={setValue}
          placeholder="Add a comment"
          replyTo={null}
          mode={{
            kind: 'list',
            forAgent,
            onForAgentChange: setForAgent,
            destination: null,
            confirmDiscard: false,
            onKeepWriting: () => {},
            onDiscard: () => {},
            onClose: () => {},
            takesFocus: false,
          }}
          onSubmit={async (call) => {
            await calls.create({ path: 'report.html', anchor: { kind: 'text', quote: 'margin' } }, call);
            setValue('');
          }}
        />
      )}
      <CommentLayerContext value={{ calls }}>
        {stored.comments?.map((c) => (
          <CommentCard key={c.comment_id} comment={c} outdated={false} open onDeleted={() => {}} place={{ kind: 'over' }} />
        ))}
      </CommentLayerContext>
    </div>
  );
}

function mockCommentsGet(impl: (url: string, opts?: { signal?: AbortSignal }) => Promise<unknown>) {
  mockApi.get.mockImplementation((url: string, opts?: { signal?: AbortSignal }) => {
    if (String(url).includes('/comments')) return impl(url, opts);
    return Promise.resolve({ data: {} });
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.patch.mockReset();
  mockApi.delete.mockReset();
  mockState.userId = 'user-1';
  mockState.forAgentLoaded = true;
  mockState.forAgentValue = false;
  mockState.forAgentWrite = vi.fn(async (next: boolean) => ({ status: 'saved', value: next }));
  mockState.modelLoaded = true;
  mockState.modelValue = null;
  mockState.modelsLoading = false;
  mockState.groups = [
    { id: 'openai', label: 'OpenAI', connections: [{ id: 'conn-1', models: ['gpt-5'] }] },
  ];
  mockState.metadata = {
    'gpt-5': { provider: 'openai', reasoning_efforts: ['low', 'medium'], display_name: 'GPT-5' },
  };
  mockState.rowStatus = () => ({});
  mockCommentsGet(async () => ({
    data: { comments: [], can_ask_agent: true, claude_code_available: false },
  }));
});

afterEach(() => {
  vi.restoreAllMocks();
});

/** The composer's filled button; the toolbar has a "Comment" of its own. */
const commentButton = () =>
  screen.getAllByRole('button', { name: 'Comment' }).filter((b) => b.getAttribute('aria-keyshortcuts') === 'Enter')[0];

describe('pure helpers', () => {
  it('detects supported file types and Excel files', () => {
    expect(sharedFileSupportsComments('report.html')).toBe(true);
    expect(sharedFileSupportsComments('notes.md')).toBe(true);
    expect(sharedFileSupportsComments('script.py')).toBe(true);
    expect(sharedFileSupportsComments('data.csv')).toBe(true);
    expect(sharedFileSupportsComments('deck.pdf')).toBe(true);
    expect(sharedFileSupportsComments('chart.png')).toBe(true);
    expect(sharedFileSupportsComments('model.xlsx')).toBe(true);
    expect(sharedFileSupportsComments('brief.docx')).toBe(false);
    expect(sharedFileSupportsComments('slides.pptx')).toBe(false);
    expect(sharedFileSupportsComments('table.parquet')).toBe(false);

    expect(isExcelPath('model.xlsx')).toBe(true);
    expect(isExcelPath('model.xls')).toBe(true);
    expect(isExcelPath('data.csv')).toBe(false);
  });

  it('uses 20s normal polling, 3s when working, and stops on 403/404', () => {
    const idle: SharedFileCommentListResponse = {
      comments: [makeComment({ agent_working: false })],
      can_ask_agent: true,
      claude_code_available: false,
    };
    const working: SharedFileCommentListResponse = {
      comments: [makeComment({ agent_working: true })],
      can_ask_agent: true,
      claude_code_available: false,
    };
    expect(sharedCommentsRefetchInterval(idle, null)).toBe(SHARED_COMMENTS_POLL_MS);
    expect(sharedCommentsRefetchInterval(working, null)).toBe(SHARED_COMMENTS_WORKING_POLL_MS);
    expect(sharedCommentsRefetchInterval(idle, httpError(403, 'forbidden', 'No access'))).toBe(false);
    expect(sharedCommentsRefetchInterval(working, httpError(404, 'not_found', 'Gone'))).toBe(false);
  });

  it('upserts and removes comments directly in sorted order', () => {
    const base: SharedFileCommentListResponse = {
      comments: [makeComment({ comment_id: 'c-2', number: 2 })],
      can_ask_agent: true,
      claude_code_available: true,
    };
    const inserted = upsertSharedFileComment(base, makeComment({ comment_id: 'c-1', number: 1 }));
    expect(inserted.comments.map((c) => c.comment_id)).toEqual(['c-1', 'c-2']);
    expect(inserted.can_ask_agent).toBe(true);

    const updated = upsertSharedFileComment(inserted, makeComment({ comment_id: 'c-1', number: 1, status: 'resolved' }));
    expect(updated.comments[0].status).toBe('resolved');

    const removed = removeSharedFileComment(updated, 'c-1');
    expect(removed.comments.map((c) => c.comment_id)).toEqual(['c-2']);
  });

  it('reuses request_key on retry, rotates on change, and clears only matching key', () => {
    let n = 0;
    const tracker = createRequestKeyTracker(() => `rk-${++n}`);
    expect(tracker.keyFor('create', '{"body":"hi"}')).toBe('rk-1');
    expect(tracker.keyFor('create', '{"body":"hi"}')).toBe('rk-1');
    expect(tracker.keyFor('create', '{"body":"hi!"}')).toBe('rk-2');
    // Stale response for rk-1 arriving after rk-2 must not clear rk-2.
    tracker.clear('create', 'rk-1');
    expect(tracker.keyFor('create', '{"body":"hi!"}')).toBe('rk-2');
    tracker.clear('create', 'rk-2');
    expect(tracker.keyFor('create', '{"body":"hi!"}')).toBe('rk-3');
  });
});

describe('SharedFileCommentsShell', () => {
  it('defaults to unchecked when never chosen and submits note with ask_agent=false', async () => {
    const user = userEvent.setup();
    const created = makeComment({ comment_id: 'c-note', number: 1 });
    mockApi.post.mockResolvedValue({ data: created });

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));
    expect(screen.getByTestId('default-for-agent')).toHaveTextContent('false');
    const checkbox = await screen.findByRole('checkbox', { name: 'For the agent' });
    expect(checkbox).not.toBeChecked();

    await user.type(screen.getByPlaceholderText('Add a comment'), 'Plain note');
    await user.click(commentButton());

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    expect(mockApi.post).toHaveBeenCalledWith(
      `/api/v1/dalton/shared-files/${ARTIFACT_ID}/comments`,
      expect.objectContaining({
        body: 'Plain note',
        ask_agent: false,
        request_key: expect.any(String),
      }),
    );
    expect(mockApi.post.mock.calls[0][1].model_name).toBeUndefined();
    expect(mockState.forAgentWrite).toHaveBeenCalledWith(false);
    expect(await screen.findByTestId('comment-count')).toHaveTextContent('1');
  });

  it('submits ask_agent=true with picked model and persists the choice', async () => {
    const user = userEvent.setup();
    mockState.forAgentValue = true;
    mockApi.post.mockResolvedValue({ data: makeComment({ agent_working: true }) });

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(mockApi.get).toHaveBeenCalled());
    const checkbox = await screen.findByRole('checkbox', { name: 'For the agent' });
    expect(checkbox).toBeChecked();

    await user.type(screen.getByPlaceholderText('Add a comment'), 'Explain margin drop');
    await user.click(screen.getByRole('button', { name: 'Send now' }));

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    expect(mockApi.post).toHaveBeenCalledWith(
      `/api/v1/dalton/shared-files/${ARTIFACT_ID}/comments`,
      expect.objectContaining({
        body: 'Explain margin drop',
        ask_agent: true,
        model_name: 'gpt-5',
        request_key: expect.any(String),
      }),
    );
    expect(mockState.forAgentWrite).toHaveBeenCalledWith(true);
  });

  it('hides For the agent and does not overwrite preference when can_ask_agent=false or no model available', async () => {
    const user = userEvent.setup();
    mockState.forAgentValue = true;
    mockApi.get.mockResolvedValue({
      data: { comments: [], can_ask_agent: false, claude_code_available: false },
    });
    mockApi.post.mockResolvedValue({ data: makeComment() });

    const { unmount } = renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(mockApi.get).toHaveBeenCalled());
    expect(screen.queryByRole('checkbox', { name: 'For the agent' })).toBeNull();
    await user.type(screen.getByPlaceholderText('Add a comment'), 'Note only');
    await user.click(commentButton());
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    expect(mockApi.post.mock.calls[0][1].ask_agent).toBe(false);
    expect(mockState.forAgentWrite).not.toHaveBeenCalled();
    expect(mockState.forAgentValue).toBe(true);
    unmount();

    // No available model
    mockApi.get.mockResolvedValue({
      data: { comments: [], can_ask_agent: true, claude_code_available: false },
    });
    mockState.groups = [];
    mockState.metadata = {};
    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );
    await waitFor(() => expect(commentGetCalls()).toHaveLength(2));
    expect(screen.queryByRole('checkbox', { name: 'For the agent' })).toBeNull();
    expect(mockState.forAgentValue).toBe(true);
  });

  it('always passes a boolean defaultForAgent (false while preferences are still loading)', async () => {
    mockState.forAgentLoaded = false;
    mockState.forAgentValue = true;
    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );
    expect(screen.getByTestId('default-for-agent')).toHaveTextContent('false');
  });

  it('reuses the same request_key on failure retry and rotates on text change', async () => {
    const user = userEvent.setup();
    mockApi.post
      .mockRejectedValueOnce(httpError(503, 'restarting', 'Service restarting'))
      .mockRejectedValueOnce(httpError(409, 'comment_resolved', 'Already resolved'))
      .mockResolvedValueOnce({ data: makeComment() });

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    const field = screen.getByPlaceholderText('Add a comment');
    await user.type(field, 'Retry me');
    await user.click(commentButton());
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    const firstKey = mockApi.post.mock.calls[0][1].request_key;
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description: 'Service restarting' }));

    // Retry identical submission -> same request_key
    await user.click(commentButton());
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
    expect(mockApi.post.mock.calls[1][1].request_key).toBe(firstKey);
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description: 'Already resolved' }));

    // Change content -> new request_key
    await user.type(field, ' updated');
    await user.click(commentButton());
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(3));
    expect(mockApi.post.mock.calls[2][1].request_key).not.toBe(firstKey);
  });

  it('shows working indicator and hides For the agent when replying to a working comment', async () => {
    const working = makeComment({ agent_working: true });
    mockApi.get.mockResolvedValue({
      data: { comments: [working], can_ask_agent: true, claude_code_available: false },
    });

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness replyMode onReplyTarget={working} />}
      </SharedFileCommentsShell>,
    );

    expect(await screen.findByText('Agent is working on it')).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: 'For the agent' })).toBeNull();
  });

  it('respects can_edit_message_id, can_resolve, and can_delete on CommentCard', async () => {
    const user = userEvent.setup();
    const editable = makeComment({
      can_edit_message_id: 'm-1',
      can_resolve: true,
      can_delete: true,
    });
    mockApi.get.mockResolvedValue({
      data: { comments: [editable], can_ask_agent: true, claude_code_available: false },
    });
    mockApi.patch.mockResolvedValue({ data: { ...editable, status: 'resolved' } });
    mockApi.delete.mockResolvedValue({});

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    expect(await screen.findByRole('button', { name: 'Resolve' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'More actions' }));
    expect(await screen.findByRole('menuitem', { name: 'Edit' })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: 'Delete' })).toBeInTheDocument();
    fireEvent.keyDown(document, { key: 'Escape' });

    await user.click(screen.getByRole('button', { name: 'Resolve' }));
    await waitFor(() =>
      expect(mockApi.patch).toHaveBeenCalledWith(
        `/api/v1/dalton/shared-files/${ARTIFACT_ID}/comments/c-1`,
        { status: 'resolved' },
      ),
    );
  });

  it('renders Former member for empty names and Agent · Answering <name> for agent replies', async () => {
    const withEmptyNames = makeComment({
      created_by_name: null,
      messages: [
        makeMessage({ message_id: 'm-1', author: 'user', body: 'Initial question', written_by: 'gone-user', written_by_name: null }),
        makeMessage({ message_id: 'm-2', seq: 2, author: 'agent', body: 'Answer text', written_by: 'user-2', written_by_name: 'Alice' }),
        makeMessage({ message_id: 'm-3', seq: 3, author: 'agent', body: 'Second answer', written_by: 'gone-user', written_by_name: null }),
      ],
    });
    mockApi.get.mockResolvedValue({
      data: { comments: [withEmptyNames], can_ask_agent: true, claude_code_available: false },
    });

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    expect(await screen.findByText('Former member')).toBeInTheDocument();
    expect(screen.getByText('Agent · Answering Alice')).toBeInTheDocument();
    expect(screen.getByText('Agent · Answering Former member')).toBeInTheDocument();
  });

  it('keeps the file open when one write is refused, and reads the list again', async () => {
    const user = userEvent.setup();
    const onStale = vi.fn();
    const gone = makeComment();
    mockApi.get.mockResolvedValueOnce({ data: { comments: [gone], can_ask_agent: true, claude_code_available: false } });
    mockApi.post.mockRejectedValue(httpError(404, 'not_found', 'Comment not found'));

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={onStale}>
        {() => <DraftAndCardsHarness replyMode onReplyTarget={gone} />}
      </SharedFileCommentsShell>,
    );
    await waitFor(() => expect(screen.getByTestId('comment-count')).toHaveTextContent('1'));
    await user.type(screen.getAllByPlaceholderText('Reply')[0], 'Too late');
    await user.click(commentButton());

    // The list read again no longer holds the comment a colleague deleted.
    await waitFor(() => expect(screen.getByTestId('comment-count')).toHaveTextContent('0'));
    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(onStale).not.toHaveBeenCalled();
  });

  it('keeps a newly written comment when an in-flight poll resolves stale', async () => {
    const user = userEvent.setup();
    let resolvePoll!: (v: { data: SharedFileCommentListResponse }) => void;
    let pollAborted = false;
    let getCount = 0;
    mockCommentsGet((_url, opts) => {
      getCount += 1;
      if (getCount === 1) {
        return Promise.resolve({ data: { comments: [], can_ask_agent: true, claude_code_available: false } });
      }
      opts?.signal?.addEventListener('abort', () => { pollAborted = true; });
      return new Promise((resolve) => { resolvePoll = resolve; });
    });
    mockApi.post.mockResolvedValueOnce({ data: makeComment({ comment_id: 'c-new', number: 1 }) });

    const { queryClient } = renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));
    // Start a poll in flight before writing.
    const pollPromise = queryClient.refetchQueries({ queryKey: queryKeys.dalton.sharedFileComments(ARTIFACT_ID, 'user-1') });
    await waitFor(() => expect(commentGetCalls()).toHaveLength(2));

    await user.type(screen.getByPlaceholderText('Add a comment'), 'Keep me');
    await user.click(commentButton());
    await waitFor(() => expect(screen.getByTestId('comment-count')).toHaveTextContent('1'));
    expect(pollAborted).toBe(true);

    // Resolving the stale poll afterward must not roll back the new comment.
    resolvePoll({ data: { comments: [], can_ask_agent: true, claude_code_available: false } });
    await pollPromise;
    expect(screen.getByTestId('comment-count')).toHaveTextContent('1');
  });

  it('refetches the full list when a write finishes before the initial read returns', async () => {
    const user = userEvent.setup();
    let resolveFirstGet!: (v: { data: SharedFileCommentListResponse }) => void;
    let getCount = 0;
    mockCommentsGet(() => {
      getCount += 1;
      if (getCount === 1) {
        return new Promise((resolve) => { resolveFirstGet = resolve; });
      }
      return Promise.resolve({
        data: { comments: [makeComment({ comment_id: 'c-1', number: 1 })], can_ask_agent: true, claude_code_available: false },
      });
    });
    mockApi.post.mockResolvedValueOnce({ data: makeComment({ comment_id: 'c-1', number: 1 }) });

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));
    // Submit before initial GET resolves (cache is empty).
    await user.type(screen.getByPlaceholderText('Add a comment'), 'Early comment');
    await user.click(commentButton());

    await waitFor(() => expect(commentGetCalls()).toHaveLength(2));
    // Resolve stale initial GET too (should already be cancelled).
    resolveFirstGet({ data: { comments: [], can_ask_agent: false, claude_code_available: false } });

    await waitFor(() => expect(screen.getByTestId('comment-count')).toHaveTextContent('1'));
    expect((await screen.findAllByRole('checkbox', { name: 'For the agent' })).length).toBeGreaterThan(0);
  });

  it('preserves the newer request_key when two submit responses arrive out of order', async () => {
    const user = userEvent.setup();
    let rejectFirst!: (err: unknown) => void;
    let resolveSecond!: (v: { data: SharedFileComment }) => void;
    mockApi.post
      .mockImplementationOnce(() => new Promise((_res, rej) => { rejectFirst = rej; }))
      .mockImplementationOnce(() => new Promise((res) => { resolveSecond = res; }))
      .mockResolvedValueOnce({ data: makeComment({ comment_id: 'c-2', number: 2 }) });

    const callsHolder: { current: { create: (at: { path: string; anchor: { kind: 'text'; quote: string } }, call: { text: string; bot: null }) => Promise<unknown> } | null } = { current: null };
    function CaptureCalls() {
      const store = useProvidedCommentStore()!;
      const sending = store.useSending({
        workspaceId: ARTIFACT_ID,
        path: 'report.html',
        draftPath: 'report.html',
        ui: {} as never,
        to: null,
        onTo: () => {},
      });
      React.useEffect(() => {
        callsHolder.current = sending.calls as typeof callsHolder.current;
      }, [sending.calls]);
      return <DraftAndCardsHarness />;
    }

    renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={vi.fn()}>
        {() => <CaptureCalls />}
      </SharedFileCommentsShell>,
    );
    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));

    const p1 = callsHolder.current!.create({ path: 'report.html', anchor: { kind: 'text', quote: 'margin' } }, { text: 'First', bot: null });
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    const trackerFirstKey = mockApi.post.mock.calls[0][1].request_key;

    const p2 = callsHolder.current!.create({ path: 'report.html', anchor: { kind: 'text', quote: 'margin' } }, { text: 'Second', bot: null });
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
    const secondKey = mockApi.post.mock.calls[1][1].request_key;
    expect(secondKey).not.toBe(trackerFirstKey);

    // Second finishes first and clears only its key.
    resolveSecond({ data: makeComment({ comment_id: 'c-2', number: 2 }) });
    await p2;

    // First fails later; retrying Second starts a new key, not blocked by First.
    rejectFirst(httpError(503, 'restarting', 'Service restarting'));
    await expect(p1).rejects.toThrow();

    await user.type(screen.getByPlaceholderText('Add a comment'), 'Second');
    await user.click(commentButton());
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(3));
    expect(mockApi.post.mock.calls[2][1].request_key).not.toBe(secondKey);
  });

  it('disables tools and comment layer on list 403 and ignores late writes', async () => {
    const onStale = vi.fn();
    let resolveWrite!: (v: { data: SharedFileComment }) => void;
    let getCount = 0;
    mockCommentsGet(() => {
      getCount += 1;
      if (getCount === 1) {
        return Promise.resolve({ data: { comments: [], can_ask_agent: true, claude_code_available: false } });
      }
      return Promise.reject(httpError(403, 'forbidden', 'No access'));
    });
    mockApi.post.mockImplementationOnce(() => new Promise((res) => { resolveWrite = res; }));

    const callsHolder: { current: { create: (at: { path: string; anchor: { kind: 'text'; quote: string } }, call: { text: string; bot: null }) => Promise<unknown> } | null } = { current: null };
    const seenProps: { hasTools: boolean; hasComments: boolean }[] = [];

    function Harness() {
      const store = useProvidedCommentStore()!;
      const sending = store.useSending({
        workspaceId: ARTIFACT_ID,
        path: 'report.html',
        draftPath: 'report.html',
        ui: {} as never,
        to: null,
        onTo: () => {},
      });
      React.useEffect(() => {
        callsHolder.current = sending.calls as typeof callsHolder.current;
      }, [sending.calls]);
      return <DraftAndCardsHarness />;
    }

    const { queryClient } = renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={onStale}>
        {(tools, comments) => {
          seenProps.push({ hasTools: tools !== null, hasComments: comments !== null });
          return <Harness />;
        }}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));
    // Start a write while still permitted.
    const writePromise = callsHolder.current!.create({ path: 'report.html', anchor: { kind: 'text', quote: 'margin' } }, { text: 'Late', bot: null });
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));

    // Next list read gets 403.
    await queryClient.refetchQueries({ queryKey: queryKeys.dalton.sharedFileComments(ARTIFACT_ID, 'user-1') });
    await waitFor(() => expect(onStale).toHaveBeenCalledTimes(1));
    expect(seenProps[seenProps.length - 1]).toEqual({ hasTools: false, hasComments: false });
    expect(queryClient.getQueryData(queryKeys.dalton.sharedFileComments(ARTIFACT_ID, 'user-1'))).toBeUndefined();

    // Late write resolves after 403 -> must not repopulate cache.
    resolveWrite({ data: makeComment({ comment_id: 'c-late', number: 1 }) });
    await writePromise;
    expect(queryClient.getQueryData(queryKeys.dalton.sharedFileComments(ARTIFACT_ID, 'user-1'))).toBeUndefined();
  });

  it('re-checks access after switching accounts', async () => {
    const onStale = vi.fn();
    let getCount = 0;
    mockCommentsGet(() => {
      getCount += 1;
      if (getCount === 1) {
        return Promise.reject(httpError(403, 'forbidden', 'No access'));
      }
      return Promise.resolve({ data: { comments: [makeComment()], can_ask_agent: true, claude_code_available: false } });
    });

    const view = renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={onStale}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(onStale).toHaveBeenCalledTimes(1));

    mockState.userId = 'user-2';
    view.rerender(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={onStale}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(screen.getByTestId('comment-count')).toHaveTextContent('1'));
  });

  it('clears comment cache and calls onStale on 403', async () => {
    const onStale = vi.fn();
    mockApi.get.mockRejectedValue(httpError(403, 'forbidden', 'No access'));

    const { queryClient } = renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={onStale}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(onStale).toHaveBeenCalledTimes(1));
    expect(queryClient.getQueryData(queryKeys.dalton.sharedFileComments(ARTIFACT_ID, 'user-1'))).toBeUndefined();
  });

  it('clears comment cache and calls onStale on 404', async () => {
    const onStale = vi.fn();
    mockApi.get.mockRejectedValue(httpError(404, 'not_found', 'Not found'));

    const { queryClient } = renderWithProviders(
      <SharedFileCommentsShell metadata={makeMeta()} isHtml onEntry onStale={onStale}>
        {() => <DraftAndCardsHarness />}
      </SharedFileCommentsShell>,
    );

    await waitFor(() => expect(onStale).toHaveBeenCalledTimes(1));
    expect(queryClient.getQueryData(queryKeys.dalton.sharedFileComments(ARTIFACT_ID, 'user-1'))).toBeUndefined();
  });
});
