/**
 * Integration tests for colleague comments wired into SharedPageView /
 * SharedVersion / SharedFileView.
 */
import { act, configure, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderWithProviders } from '@/test/utils';
import type { SharedPublicFileMetadata } from '@/pages/SharedChat/api';
import SharedPageView from '@/pages/SharedChat/SharedPageView';

// The comment shell loads on demand; its first import can take over a second on a busy machine.
configure({ asyncUtilTimeout: 5000 });

const state = vi.hoisted(() => ({
  shellLoaded: false,
  apiGet: vi.fn(),
  lastFileViewerComments: undefined as unknown,
  lastOverlayPresent: false,
  emitDocState: null as ((s: { kind: string; path?: string; currentUrl?: string | null }, key: string | null) => void) | null,
  switchSubDoc: null as ((path: string) => void) | null,
  frameKeyHistory: [] as string[],
  frameMounts: 0,
}));

const commentGetCalls = () =>
  state.apiGet.mock.calls.filter(([url]) => String(url).includes('/api/v1/dalton/shared-files/') && String(url).includes('/comments'));

vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'light' }) }));
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ userId: 'u-1', isInitialized: true }) }));
vi.mock('@/api/client', () => ({
  api: {
    defaults: { baseURL: '' },
    get: state.apiGet,
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));
vi.mock('@/hooks/usePreferenceKey', () => ({
  usePreferenceKey: (key: string) => ({
    value: key === 'shared_comment_for_agent' ? false : null,
    isLoaded: true,
    write: vi.fn(async () => ({ status: 'saved', value: false })),
  }),
}));
vi.mock('@/hooks/useModelPickerOptions', () => ({
  useModelPickerOptions: () => ({
    defaultModel: null,
    validModelNames: new Set(['gpt-5']),
    isLoading: false,
    list: {
      groups: [{ id: 'openai', label: 'OpenAI', connections: [{ id: 'c1', models: ['gpt-5'] }] }],
      metadata: { 'gpt-5': { provider: 'openai', reasoning_efforts: [] } },
      rawMetadata: {},
      seriesCatalog: [],
      selectableSeries: [],
      customModels: [],
      rowStatus: () => ({}),
    },
  }),
}));

vi.mock('@/pages/ChatAgent/components/viewers/html/comments/lazyCommentLayer', () => ({
  LazyCommentLayer: Object.assign(
    () => <div data-testid="html-comment-layer" />,
    { preload: vi.fn(async () => {}) },
  ),
}));

vi.mock('@/pages/ChatAgent/components/viewers/html/BridgedFrame', () => ({
  BridgedFrame: ({
    source,
    overlay,
    onDocStateChange,
  }: {
    source: { key: string; src: string };
    overlay?: (bridge: unknown, view: { key: string; shown: boolean }) => React.ReactNode;
    onDocStateChange?: (s: { kind: string; path?: string; currentUrl?: string | null }, key: string | null) => void;
  }) => {
    state.frameKeyHistory.push(source.key);
    state.emitDocState = onDocStateChange ?? null;
    state.lastOverlayPresent = Boolean(overlay);
    React.useEffect(() => { state.frameMounts += 1; }, []);
    return (
      <div data-testid="mock-bridged-frame">
        {overlay ? overlay({}, { key: source.key, shown: true }) : null}
      </div>
    );
  },
}));

vi.mock('@/pages/SharedChat/SharedFileView', () => ({
  FileBody: ({
    path,
    comments,
    rawSource,
    onActivePathChange,
  }: {
    path: string;
    comments?: unknown;
    rawSource?: boolean;
    onActivePathChange?: (p: string) => void;
  }) => {
    state.lastFileViewerComments = comments;
    state.switchSubDoc = onActivePathChange ?? null;
    return (
      <div data-testid="mock-file-body" data-raw={String(Boolean(rawSource))} data-has-comments={String(Boolean(comments))}>
        {path}
      </div>
    );
  },
}));

vi.mock('@/components/dalton/sharedComments/SharedFileCommentsShell', async (importOriginal) => {
  state.shellLoaded = true;
  return importOriginal<Record<string, unknown>>();
});

function makeMeta(overrides: Partial<SharedPublicFileMetadata> = {}): SharedPublicFileMetadata {
  return {
    kind: 'file',
    access: 'public',
    audience: 'organization',
    artifact_id: 'art-share-1',
    name: 'report.html',
    path: 'report.html',
    title: null,
    seq: 1,
    frame_base: '/api/v1/dalton/monitors/g/d1/',
    isolated: false,
    expires_in: 3600,
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  state.shellLoaded = false;
  state.lastFileViewerComments = undefined;
  state.lastOverlayPresent = false;
  state.emitDocState = null;
  state.switchSubDoc = null;
  state.frameKeyHistory = [];
  state.frameMounts = 0;
  state.apiGet.mockResolvedValue({
    data: { comments: [], can_ask_agent: true, claude_code_available: false },
  });
});

describe('SharedPageView colleague comments', () => {
  it('does not load comment shell or send requests when can_comment is absent or false', async () => {
    const view = renderWithProviders(<SharedPageView code="c1" metadata={makeMeta()} onStale={vi.fn()} />);
    await screen.findByTestId('mock-bridged-frame');
    expect(state.shellLoaded).toBe(false);
    expect(commentGetCalls()).toHaveLength(0);
    expect(screen.queryByTestId('shared-comment-tools')).toBeNull();
    expect(state.lastOverlayPresent).toBe(false);

    view.rerender(<SharedPageView code="c1" metadata={makeMeta({ can_comment: false })} onStale={vi.fn()} />);
    expect(state.shellLoaded).toBe(false);
    expect(commentGetCalls()).toHaveLength(0);
    expect(screen.queryByTestId('shared-comment-tools')).toBeNull();
  });

  it('does not load comment shell for download-only files even if can_comment is true', async () => {
    renderWithProviders(
      <SharedPageView
        code="c1"
        metadata={makeMeta({ name: 'report.docx', path: 'report.docx', can_comment: true })}
        onStale={vi.fn()}
      />,
    );
    await screen.findByTestId('mock-file-body');
    expect(state.shellLoaded).toBe(false);
    expect(commentGetCalls()).toHaveLength(0);
    expect(screen.queryByTestId('shared-comment-tools')).toBeNull();
  });

  it('loads comment tools and BridgedFrame overlay for HTML with can_comment=true, and disables off entry without double opacity', async () => {
    renderWithProviders(
      <SharedPageView code="c1" metadata={makeMeta({ can_comment: true })} onStale={vi.fn()} />,
    );

    const tools = await screen.findByTestId('shared-comment-tools');
    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));
    expect(state.shellLoaded).toBe(true);
    expect(tools).not.toHaveAttribute('data-disabled');
    expect(await screen.findByTestId('html-comment-layer')).toBeInTheDocument();

    // Navigating HTML frame to a sub-page disables tools and unmounts overlay.
    act(() => state.emitDocState?.({ kind: 'linked', path: 'sub.html' }, state.frameKeyHistory[0]));
    await waitFor(() => expect(screen.getByTestId('shared-comment-tools')).toHaveAttribute('data-disabled', 'true'));
    // Only the wrapper dims: a disabled inner button would dim a second time.
    const offEntryTools = screen.getByTestId('shared-comment-tools');
    expect(offEntryTools).toHaveClass('opacity-50');
    expect(offEntryTools).toHaveAttribute('inert');
    expect(offEntryTools.querySelector('[aria-disabled="true"]')).toBeNull();
    expect(screen.queryByTestId('html-comment-layer')).toBeNull();

    // Returning to entry page restores tools and overlay.
    act(() => state.emitDocState?.({ kind: 'current', path: 'report.html' }, state.frameKeyHistory[0]));
    await waitFor(() => expect(screen.getByTestId('shared-comment-tools')).not.toHaveAttribute('data-disabled'));
    expect(await screen.findByTestId('html-comment-layer')).toBeInTheDocument();
  });

  it('keeps the same HTML frame key across metadata renewal', async () => {
    const view = renderWithProviders(
      <SharedPageView code="c1" metadata={makeMeta({ can_comment: true, frame_base: '/g1/' })} onStale={vi.fn()} />,
    );
    await screen.findByTestId('shared-comment-tools');
    // The page is drawn once: never before the comment shell and again inside it.
    expect(state.frameMounts).toBe(1);
    const initialKey = state.frameKeyHistory[state.frameKeyHistory.length - 1];

    view.rerender(
      <SharedPageView code="c1" metadata={makeMeta({ can_comment: true, frame_base: '/g2/' })} onStale={vi.fn()} />,
    );
    await screen.findByTestId('shared-comment-tools');
    expect(state.frameKeyHistory[state.frameKeyHistory.length - 1]).toBe(initialKey);
  });

  it('shows comment tools on Markdown and disables them on View raw or sub-document navigation', async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <SharedPageView
        code="c1"
        metadata={makeMeta({ name: 'README.md', path: 'README.md', can_comment: true })}
        onStale={vi.fn()}
      />,
    );

    const tools = await screen.findByTestId('shared-comment-tools');
    await waitFor(() => expect(commentGetCalls()).toHaveLength(1));
    expect(tools).not.toHaveAttribute('data-disabled');
    expect(state.lastFileViewerComments).toBeTruthy();

    // Toggle View raw
    await user.click(screen.getByRole('button', { name: 'View raw' }));
    await waitFor(() => expect(screen.getByTestId('shared-comment-tools')).toHaveAttribute('data-disabled', 'true'));
    expect(state.lastFileViewerComments).toBeNull();

    // Back to rendered
    await user.click(screen.getByRole('button', { name: 'View rendered' }));
    await waitFor(() => expect(screen.getByTestId('shared-comment-tools')).not.toHaveAttribute('data-disabled'));
    expect(state.lastFileViewerComments).toBeTruthy();

    // Open sub-document inside Markdown
    act(() => state.switchSubDoc?.('notes/sub.md'));
    await waitFor(() => expect(screen.getByTestId('shared-comment-tools')).toHaveAttribute('data-disabled', 'true'));
    expect(state.lastFileViewerComments).toBeNull();

    // Return to entry Markdown document
    act(() => state.switchSubDoc?.('README.md'));
    await waitFor(() => expect(screen.getByTestId('shared-comment-tools')).not.toHaveAttribute('data-disabled'));
    expect(state.lastFileViewerComments).toBeTruthy();
  });
});
