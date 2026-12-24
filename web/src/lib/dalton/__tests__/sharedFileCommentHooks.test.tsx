/**
 * Tests for the optional upstream comment component extensions used by Dalton
 * shared-file comments (`DALTON-HOOK(shared-file-comments)`).
 */
import { fireEvent, renderHook, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useReducer, useState, type ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { runAuthResets } from '@/lib/authResets';
import { renderWithProviders } from '@/test/utils';
import type { ArtifactComment, ArtifactCommentMessage } from '@/types/api';
import { boxReducer, initialBox, type BoxAction } from '@/pages/ChatAgent/components/viewers/html/comments/boxReducer';
import { CommentCard } from '@/pages/ChatAgent/components/viewers/html/comments/CommentCard';
import { CommentComposer, type ComposerMode } from '@/pages/ChatAgent/components/viewers/html/comments/CommentComposer';
import { keepDraft, readDraft } from '@/pages/ChatAgent/components/viewers/html/comments/commentDrafts';
import { CommentLayerContext, useCommentLook, type LayerShared } from '@/pages/ChatAgent/components/viewers/html/comments/commentLayerContext';
import type { CommentCardCalls } from '@/lib/dalton/commentCardCalls';
import { CommentStoreContext, type CommentCalls, type CommentStore } from '@/pages/ChatAgent/components/viewers/html/comments/commentStore';
import { CommentSurfaceContext, type CommentSurface } from '@/pages/ChatAgent/components/viewers/html/comments/commentSurface';
import { openingBox, useKeptDraft } from '@/pages/ChatAgent/components/viewers/html/comments/useKeptDraft';
import type { PagePick } from '@/pages/ChatAgent/components/viewers/html/pageProtocol';

vi.mock('@/lib/threadLifecycle/store', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useThreadFlags: () => ({ isRunning: false, status: 'idle' }),
}));

const RECT = { x: 10, y: 20, width: 100, height: 30 };

const pick = (quote = 'Q3'): PagePick => ({ anchor: { kind: 'text', quote }, rect: RECT, title: 'Report' });

const message = (id: string, author: 'user' | 'agent', body: string, seq = 1): ArtifactCommentMessage => ({
  message_id: id,
  seq,
  author,
  body,
  sent_at: null,
  request_key: null,
  thread_id: null,
  created_at: '2026-12-01T00:00:00Z',
} as ArtifactCommentMessage);

const makeComment = (overrides: Partial<ArtifactComment> = {}): ArtifactComment => ({
  comment_id: 'c-1',
  artifact_id: 'a-1',
  number: 1,
  kind: 'file',
  path: 'report.html',
  file_sha256: null,
  title: null,
  anchor: { kind: 'text', quote: 'the margin' },
  status: 'open',
  delivery: 'note',
  thread_id: null,
  thread_title: null,
  thread_archived: false,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  resolved_at: null,
  messages: [message('m-1', 'user', 'Check the margin', 1)],
  read_through: 0,
  unread: 0,
  ...overrides,
});

function makeStore(calls: CommentCalls): CommentStore {
  return {
    key: 'dalton-test',
    drafts: 'dalton-test',
    pictures: false,
    useComments: () => ({ comments: [], loaded: true, fetching: false, failed: false, retry: () => {} }),
    useTally: () => ({ comments: [], failed: false }),
    useSending: () => ({ calls }),
    useReplyDraft: () => useState(''),
  };
}

function makeCardCalls(overrides: Partial<CommentCardCalls> = {}): CommentCardCalls {
  return {
    editMessageId: () => null,
    canResolve: () => false,
    canDelete: () => false,
    edit: vi.fn(async () => {}),
    setStatus: vi.fn(async () => {}),
    remove: vi.fn(async () => {}),
    ...overrides,
  };
}

function draftMode(overrides: Partial<Extract<ComposerMode, { kind: 'list' }>> = {}): ComposerMode {
  return {
    kind: 'list',
    forAgent: true,
    onForAgentChange: vi.fn(),
    destination: null,
    confirmDiscard: false,
    onKeepWriting: vi.fn(),
    onDiscard: vi.fn(),
    onClose: vi.fn(),
    takesFocus: false,
    ...overrides,
  };
}

afterEach(() => {
  localStorage.clear();
  runAuthResets();
  vi.restoreAllMocks();
});

describe('defaultForAgent: false', () => {
  it('defaults new, picked, and saved-reset drafts to unchecked in boxReducer', () => {
    const start = initialBox({ doc: '1:a', listOpen: false, defaultForAgent: false });
    expect(start.forAgent).toBe(false);

    const afterPick = boxReducer(start, { type: 'pick', pick: pick(), path: 'report.html', selected: false, extend: false });
    expect(afterPick.forAgent).toBe(false);

    // Ticking and writing carries through when extending/repicking with text.
    const ticked = boxReducer(
      boxReducer(afterPick, { type: 'write', text: 'check this' }),
      { type: 'forAgent', on: true },
    );
    expect(ticked.forAgent).toBe(true);

    const moved = boxReducer(ticked, { type: 'pick', pick: pick('Q4'), path: 'report.html', selected: false, extend: false });
    expect(moved.forAgent).toBe(true);

    // Saving resets back to defaultForAgent (false).
    const serial = moved.open?.kind === 'draft' ? moved.open.serial : -1;
    const saved = boxReducer(moved, { type: 'saved', id: 'c-9', serial });
    expect(saved.forAgent).toBe(false);
    expect(saved.text).toBe('');

    // Empty pick starts unchecked again.
    const nextEmpty = boxReducer(saved, { type: 'pick', pick: pick('Q5'), path: 'report.html', selected: false, extend: false });
    expect(nextEmpty.forAgent).toBe(false);
  });

  it('keeps defaultForAgent: true when omitted in boxReducer', () => {
    const start = initialBox({ doc: '1:a', listOpen: false });
    expect(start.forAgent).toBe(true);
    const picked = boxReducer(start, { type: 'pick', pick: pick(), path: 'report.html', selected: false, extend: false });
    const unticked = boxReducer(picked, { type: 'forAgent', on: false });
    const repicked = boxReducer(unticked, { type: 'pick', pick: pick('Q4'), path: 'report.html', selected: false, extend: false });
    expect(repicked.forAgent).toBe(true);
  });

  it('follows a default that loads or changes later, leaving a draft with words as it is', () => {
    const start = initialBox({ doc: '1:a', listOpen: false, defaultForAgent: false });
    const followed = boxReducer(start, { type: 'defaultForAgent', on: true });
    expect(followed.forAgent).toBe(true);
    const picked = boxReducer(followed, { type: 'pick', pick: pick(), path: 'report.html', selected: false, extend: false });
    expect(picked.forAgent).toBe(true);
    const written = boxReducer(picked, { type: 'write', text: 'check this' });
    const later = boxReducer(written, { type: 'defaultForAgent', on: false });
    expect(later.forAgent).toBe(true);
    expect(boxReducer(later, { type: 'endDraft', keepHover: false }).forAgent).toBe(false);
  });

  it('starts the next reply from the default as the surface has it once the reply is sent', async () => {
    const user = userEvent.setup();
    function RememberHarness() {
      const [value, setValue] = useState('');
      const [last, setLast] = useState(false);
      return (
        <CommentSurfaceContext value={{ defaultForAgent: last }}>
          <CommentComposer
            value={value}
            onChange={setValue}
            placeholder="Reply"
            canQueue={false}
            canSend
            mode={{ kind: 'reply' }}
            onSubmit={async (route) => {
              setLast(route !== 'note');
              setValue('');
            }}
          />
        </CommentSurfaceContext>
      );
    }
    renderWithProviders(<RememberHarness />);
    const field = screen.getByPlaceholderText('Reply');
    const checkbox = screen.getByRole('checkbox');
    expect(checkbox).not.toBeChecked();
    await user.click(checkbox);
    await user.type(field, 'Ask this');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(field).toHaveValue(''));
    expect(checkbox).toBeChecked();
    await user.click(checkbox);
    await user.type(field, 'Just a note');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(field).toHaveValue(''));
    expect(checkbox).not.toBeChecked();
  });

  it('falls back to defaultForAgent for missing or invalid forAgent in stored drafts while honoring explicit choices', () => {
    const storedDraft = {
      draft: { anchor: pick().anchor, rect: RECT, path: 'a.html', title: 'Report' },
      text: 'saved words',
      forAgent: true,
      to: null,
    };
    const entry = keepDraft('ws-1', 'file', storedDraft)!;
    const [key] = Object.keys(localStorage).filter((k) => k.includes('commentDraft:'));

    // Missing forAgent field
    const withoutField = { ...JSON.parse(entry) };
    delete withoutField.forAgent;
    localStorage.setItem(key, JSON.stringify(withoutField));
    runAuthResets();
    expect(readDraft('ws-1', 'file', 'a.html')?.forAgent).toBe(true);
    expect(readDraft('ws-1', 'file', 'a.html', false)?.forAgent).toBe(false);

    // Invalid forAgent field
    localStorage.setItem(key, JSON.stringify({ ...withoutField, forAgent: 'invalid' }));
    runAuthResets();
    expect(readDraft('ws-1', 'file', 'a.html', false)?.forAgent).toBe(false);

    // Explicit true stays true even under defaultForAgent: false
    localStorage.setItem(key, JSON.stringify({ ...withoutField, forAgent: true }));
    runAuthResets();
    expect(readDraft('ws-1', 'file', 'a.html', false)?.forAgent).toBe(true);

    // Explicit false stays false even under defaultForAgent: true
    localStorage.setItem(key, JSON.stringify({ ...withoutField, forAgent: false }));
    runAuthResets();
    expect(readDraft('ws-1', 'file', 'a.html', true)?.forAgent).toBe(false);
  });

  it('uses surface defaultForAgent when openingBox and useKeptDraft restore a draft lacking forAgent', () => {
    const entry = keepDraft('ws-1', 'file', {
      draft: { anchor: pick().anchor, rect: RECT, path: 'a.html', title: null },
      text: 'legacy',
      forAgent: true,
      to: null,
    })!;
    const [key] = Object.keys(localStorage).filter((k) => k.includes('commentDraft:'));
    const withoutField = { ...JSON.parse(entry) };
    delete withoutField.forAgent;
    localStorage.setItem(key, JSON.stringify(withoutField));
    runAuthResets();

    const surface: CommentSurface = { defaultForAgent: false };
    const wrapper = ({ children }: { children: ReactNode }) => (
      <CommentSurfaceContext value={surface}>{children}</CommentSurfaceContext>
    );

    const { result, rerender } = renderHook(({ path }: { path: string }) => {
      const place = { workspaceId: 'ws-1', kind: 'file', path };
      const [box, dispatchBox] = useReducer(
        boxReducer,
        { doc: 'd', listOpen: false, defaultForAgent: false },
        (s) => openingBox(s, place),
      );
      const draft = (box.open?.kind === 'draft' ? box.open.draft : null) ?? box.listed?.draft ?? null;
      useKeptDraft({ ...place, box, draft, dispatchBox, askedHere: false });
      return { box, dispatchBox };
    }, { initialProps: { path: 'a.html' }, wrapper });

    expect(result.current.box.forAgent).toBe(false);

    // Switch to another file with a draft that explicitly has forAgent: true
    keepDraft('ws-1', 'file', {
      draft: { anchor: pick('Q2').anchor, rect: RECT, path: 'b.html', title: null },
      text: 'explicit',
      forAgent: true,
      to: null,
    });
    rerender({ path: 'b.html' });
    expect(result.current.box.text).toBe('explicit');
    expect(result.current.box.forAgent).toBe(true);

    // Dispatch a reset action to confirm defaultForAgent stays false
    const end: BoxAction = { type: 'endDraft', keepHover: false };
    expect(boxReducer(result.current.box, end).forAgent).toBe(false);
  });

  it('starts reply box unchecked and resets it after a successful reply, while preserving state on failure', async () => {
    const user = userEvent.setup();
    const submitted: string[] = [];
    let shouldFail = false;

    function ReplyHarness() {
      const [value, setValue] = useState('');
      return (
        <CommentSurfaceContext value={{ defaultForAgent: false }}>
          <CommentComposer
            value={value}
            onChange={setValue}
            placeholder="Reply"
            canQueue={false}
            canSend
            mode={{ kind: 'reply' }}
            onSubmit={async (route) => {
              if (shouldFail) throw new Error('network error');
              submitted.push(route);
              setValue('');
            }}
          />
        </CommentSurfaceContext>
      );
    }

    renderWithProviders(<ReplyHarness />);
    const checkbox = screen.getByRole('checkbox', { name: 'For the agent' });
    const field = screen.getByRole('textbox');

    // Initial state is unchecked
    expect(checkbox).not.toBeChecked();

    // First reply: check the box and send -> succeeds -> resets to unchecked
    await user.click(checkbox);
    expect(checkbox).toBeChecked();
    await user.type(field, 'First question');
    fireEvent.keyDown(field, { key: 'Enter' });

    await waitFor(() => expect(submitted).toEqual(['send']));
    await waitFor(() => expect(checkbox).not.toBeChecked());

    // Second reply: starts unchecked; submit without ticking sends note
    await user.type(field, 'Second note');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(submitted).toEqual(['send', 'note']));
    expect(checkbox).not.toBeChecked();

    // Failed reply: tick, type, reject -> text AND checkbox are preserved
    shouldFail = true;
    await user.click(checkbox);
    expect(checkbox).toBeChecked();
    await user.type(field, 'Keep this text');
    fireEvent.keyDown(field, { key: 'Enter' });

    await screen.findByRole('alert');
    expect(field).toHaveValue('Keep this text');
    expect(checkbox).toBeChecked();
  });

  it('does not reset the reply checkbox when defaultForAgent is omitted', async () => {
    const user = userEvent.setup();
    const submitted: string[] = [];

    function UpstreamReplyHarness() {
      const [value, setValue] = useState('');
      return (
        <CommentComposer
          value={value}
          onChange={setValue}
          placeholder="Reply"
          canQueue={false}
          canSend
          mode={{ kind: 'reply' }}
          onSubmit={async (route) => {
            submitted.push(route);
            setValue('');
          }}
        />
      );
    }

    renderWithProviders(<UpstreamReplyHarness />);
    const checkbox = screen.getByRole('checkbox', { name: 'For the agent' });
    const field = screen.getByRole('textbox');
    expect(checkbox).toBeChecked();

    await user.type(field, 'Follow up');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(submitted).toEqual(['send']));
    expect(checkbox).toBeChecked();
  });
});

describe('destination disclosure and noteOnly behavior', () => {
  it('does not mount the destination disclosure wrapper when destination is null', () => {
    const { container } = renderWithProviders(
      <CommentComposer
        value="hello"
        onChange={vi.fn()}
        placeholder="Comment"
        canQueue={false}
        canSend
        onSubmit={vi.fn(async () => {})}
        mode={draftMode({ destination: null, forAgent: true })}
      />,
    );
    expect(container.querySelector('.pt-0\\.5')).toBeNull();
  });

  it('mounts the destination disclosure when destination is provided', () => {
    renderWithProviders(
      <CommentComposer
        value="hello"
        onChange={vi.fn()}
        placeholder="Comment"
        canQueue={false}
        canSend
        onSubmit={vi.fn(async () => {})}
        mode={draftMode({ destination: <div data-testid="dest">To: thread</div>, forAgent: true })}
      />,
    );
    expect(screen.getByTestId('dest')).toBeInTheDocument();
  });

  it('hides the checkbox and submits as note via button, Enter, and Mod+Enter when noteOnly', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn(async () => {});
    renderWithProviders(
      <CommentComposer
        value="Excel note"
        onChange={vi.fn()}
        placeholder="Comment"
        canQueue={false}
        canSend={false}
        noteOnly
        onSubmit={onSubmit}
        mode={draftMode({ destination: null, forAgent: true })}
      />,
    );

    expect(screen.queryByRole('checkbox', { name: 'For the agent' })).toBeNull();
    const submitButton = screen.getByRole('button', { name: 'Save note' });
    const field = screen.getByRole('textbox');

    await user.click(submitButton);
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenLastCalledWith('note');

    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    expect(onSubmit).toHaveBeenLastCalledWith('note');

    fireEvent.keyDown(field, { key: 'Enter', metaKey: true });
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(3));
    expect(onSubmit).toHaveBeenLastCalledWith('note');
  });

  it('keeps the checkbox visible when destination is present even while canSend is false', () => {
    renderWithProviders(
      <CommentComposer
        value="Draft"
        onChange={vi.fn()}
        placeholder="Comment"
        canQueue={false}
        canSend={false}
        onSubmit={vi.fn(async () => {})}
        mode={draftMode({ destination: <div data-testid="dest">To: loading</div>, forAgent: true })}
      />,
    );
    expect(screen.getByRole('checkbox', { name: 'For the agent' })).toBeInTheDocument();
  });
});

describe('a reply where nothing new is passed', () => {
  it('keeps the checkbox and holds Enter while where it goes is not known', () => {
    const onSubmit = vi.fn(async () => {});
    renderWithProviders(
      <CommentComposer value="Hold this" onChange={vi.fn()} placeholder="Reply" canQueue={false} canSend={false} onSubmit={onSubmit} mode={{ kind: 'reply' }} />,
    );
    expect(screen.getByRole('checkbox', { name: 'For the agent' })).toBeChecked();
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' });
    expect(onSubmit).not.toHaveBeenCalled();
  });
});

it('keeps the tick of a reply already being written when the default changes', async () => {
  const user = userEvent.setup();
  function Harness() {
    const [value, setValue] = useState('');
    const [last, setLast] = useState(false);
    return (
      <CommentSurfaceContext value={{ defaultForAgent: last }}>
        <button type="button" onClick={() => setLast(true)}>default on</button>
        <CommentComposer value={value} onChange={setValue} placeholder="Reply" canQueue={false} canSend onSubmit={async () => setValue('')} mode={{ kind: 'reply' }} />
      </CommentSurfaceContext>
    );
  }
  renderWithProviders(<Harness />);
  const checkbox = screen.getByRole('checkbox');
  await user.type(screen.getByRole('textbox'), 'Half written');
  await user.click(screen.getByRole('button', { name: 'default on' }));
  expect(checkbox).not.toBeChecked();
  fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' });
  await waitFor(() => expect(checkbox).toBeChecked());
});

describe('calls.card actions and permissions on CommentCard', () => {
  function renderCard(comment: ArtifactComment, card: CommentCardCalls | undefined, onDeleted = vi.fn(), working?: (c: ArtifactComment) => boolean) {
    const calls: CommentCalls = { Composer: () => null, create: vi.fn(), card, working };
    const store = makeStore(calls);
    const layer: LayerShared = { calls };
    return renderWithProviders(
      <CommentStoreContext value={store}>
        <CommentLayerContext value={layer}>
          <CommentCard comment={comment} outdated={false} open onDeleted={onDeleted} place={{ kind: 'over' }} />
        </CommentLayerContext>
      </CommentStoreContext>,
    );
  }

  it('keeps header actions hidden when calls.card is omitted', () => {
    renderCard(makeComment(), undefined);
    expect(screen.queryByRole('button', { name: 'Resolve' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'More actions' })).toBeNull();
  });

  it('hides all buttons when every permission on calls.card is false', () => {
    renderCard(makeComment(), makeCardCalls());
    expect(screen.queryByRole('button', { name: 'Resolve' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'More actions' })).toBeNull();
  });

  it('shows Resolve without an empty More actions menu when only canResolve is true', async () => {
    const user = userEvent.setup();
    const card = makeCardCalls({ canResolve: () => true });
    const c = makeComment();
    renderCard(c, card);

    expect(screen.queryByRole('button', { name: 'More actions' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Resolve' }));
    await waitFor(() => expect(card.setStatus).toHaveBeenCalledWith(c, 'resolved'));
  });

  it('edits the permitted message and saves the trimmed body via calls.card.edit', async () => {
    const user = userEvent.setup();
    const card = makeCardCalls({ editMessageId: () => 'm-2' });
    const c = makeComment({
      messages: [
        message('m-1', 'user', 'First', 1),
        message('m-2', 'user', 'Typo here', 2),
      ],
    });
    renderCard(c, card);

    expect(screen.queryByRole('button', { name: 'Resolve' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'More actions' }));
    const editItem = await screen.findByRole('menuitem', { name: 'Edit' });
    expect(screen.queryByRole('menuitem', { name: 'Delete' })).toBeNull();
    await user.click(editItem);

    const editField = await screen.findByRole('textbox', { name: 'Edit the comment' });
    await user.clear(editField);
    await user.type(editField, '  Fixed text  ');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(card.edit).toHaveBeenCalledWith(c, 'm-2', 'Fixed text'));
  });

  it('reopens a resolved comment when canResolve is true and hides Delete when canDelete is false', async () => {
    const user = userEvent.setup();
    const card = makeCardCalls({ canResolve: () => true, canDelete: () => false });
    const c = makeComment({ status: 'resolved' });
    renderCard(c, card);

    await user.click(screen.getByRole('button', { name: 'More actions' }));
    const reopenItem = await screen.findByRole('menuitem', { name: 'Reopen' });
    expect(screen.queryByRole('menuitem', { name: 'Delete' })).toBeNull();
    await user.click(reopenItem);
    await waitFor(() => expect(card.setStatus).toHaveBeenCalledWith(c, 'open'));
  });

  it('confirms and deletes a comment via calls.card.remove and triggers onDeleted', async () => {
    const user = userEvent.setup();
    const card = makeCardCalls({ canDelete: () => true });
    const onDeleted = vi.fn();
    const c = makeComment();
    renderCard(c, card, onDeleted);

    await user.click(screen.getByRole('button', { name: 'More actions' }));
    const deleteItem = await screen.findByRole('menuitem', { name: 'Delete' });
    expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
    await user.click(deleteItem);

    await screen.findByText('Delete this comment and its replies?');
    await user.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(card.remove).toHaveBeenCalledWith(c));
    expect(onDeleted).toHaveBeenCalledTimes(1);
  });
});

describe('calls.card when a call fails or a permission goes', () => {
  function tree(comment: ArtifactComment, card: CommentCardCalls, onDeleted = vi.fn()) {
    const calls: CommentCalls = { Composer: () => null, create: vi.fn(), card };
    return (
      <CommentStoreContext value={makeStore(calls)}>
        <CommentLayerContext value={{ calls }}>
          <CommentCard comment={comment} outdated={false} open onDeleted={onDeleted} place={{ kind: 'over' }} />
        </CommentLayerContext>
      </CommentStoreContext>
    );
  }

  it('says so and keeps the card when a delete is refused', async () => {
    const user = userEvent.setup();
    const onDeleted = vi.fn();
    const card = makeCardCalls({ canDelete: () => true, remove: vi.fn(async () => { throw new Error('403'); }) });
    renderWithProviders(tree(makeComment(), card, onDeleted));
    await user.click(screen.getByRole('button', { name: 'More actions' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    await user.click(await screen.findByRole('button', { name: 'Delete' }));
    await screen.findByRole('alert');
    expect(onDeleted).not.toHaveBeenCalled();
  });

  it('drops the delete question when the permission goes, and does not ask again when it returns', async () => {
    const user = userEvent.setup();
    const c = makeComment();
    const may = makeCardCalls({ canDelete: () => true });
    const { rerender } = renderWithProviders(tree(c, may));
    await user.click(screen.getByRole('button', { name: 'More actions' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    await screen.findByRole('button', { name: 'Delete' });
    rerender(tree(c, makeCardCalls()));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull());
    rerender(tree(c, may));
    expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull();
  });

  it('ends an edit once the comment is resolved', async () => {
    const user = userEvent.setup();
    const card = makeCardCalls({ editMessageId: () => 'm-1' });
    const c = makeComment({ messages: [message('m-1', 'user', 'Typo', 1)] });
    const { rerender } = renderWithProviders(tree(c, card));
    await user.click(screen.getByRole('button', { name: 'More actions' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    await screen.findByRole('textbox', { name: 'Edit the comment' });
    rerender(tree({ ...c, status: 'resolved' }, card));
    await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Edit the comment' })).toBeNull());
  });
});

describe('calls.working indicator', () => {
  it('returns false when working is omitted and reads calls.working(comment) when provided', () => {
    const c = makeComment();
    const withoutWorking: LayerShared = { calls: { Composer: () => null, create: vi.fn() } };
    const { result: off } = renderHook(() => useCommentLook(c), {
      wrapper: ({ children }) => <CommentLayerContext value={withoutWorking}>{children}</CommentLayerContext>,
    });
    expect(off.current.working).toBe(false);

    const working = vi.fn((comment: ArtifactComment) => comment.comment_id === 'c-1');
    const withWorking: LayerShared = { calls: { Composer: () => null, create: vi.fn(), working } };
    const { result: on } = renderHook(() => useCommentLook(c), {
      wrapper: ({ children }) => <CommentLayerContext value={withWorking}>{children}</CommentLayerContext>,
    });
    expect(on.current.working).toBe(true);
    expect(working).toHaveBeenCalledWith(c);
  });

  it('shows the working indicator on CommentCard when calls.working returns true', () => {
    const calls: CommentCalls = { Composer: () => null, create: vi.fn(), working: () => true };
    renderWithProviders(
      <CommentStoreContext value={makeStore(calls)}>
        <CommentLayerContext value={{ calls }}>
          <CommentCard comment={makeComment()} outdated={false} open onDeleted={vi.fn()} place={{ kind: 'over' }} />
        </CommentLayerContext>
      </CommentStoreContext>,
    );
    expect(screen.getByText('Agent is working on it')).toBeInTheDocument();
  });
});
