import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { CommentTools } from '@/pages/ChatAgent/components/viewers/html/comments/CommentTools';
import { FileBotChip } from '@/pages/ChatAgent/components/filePanel/FileBotChip';
import type { CommentUi } from '@/pages/ChatAgent/components/viewers/html/comments/useCommentUi';
import { resolveFileCrumbControls } from '../fileCrumbTools';

const stubUi: CommentUi = {
  modeTab: null,
  setMode: vi.fn(),
  listTab: null,
  setList: vi.fn(),
  draftTabs: new Set(),
  showDraft: vi.fn(),
  focus: null,
  requestFocus: vi.fn(),
  focusHandled: vi.fn(),
  takesWords: vi.fn(() => false),
  commentOnWords: vi.fn(),
  registerWordsTaker: vi.fn(() => vi.fn()),
  askInChat: null,
  docOf: vi.fn((_tabId, opened) => opened),
  showDoc: vi.fn(),
  sends: {
    get: vi.fn(() => undefined),
    sending: vi.fn(),
    taken: vi.fn(),
    refused: vi.fn(),
    clear: vi.fn(),
    release: vi.fn(() => false),
  },
};

const base = {
  isMobile: false,
  viewer: 'html' as string | null,
  isEditing: false,
  htmlDocState: null,
  hasCommentsPath: true,
  comments: stubUi,
  tabId: 'tab-1',
  workspaceId: 'ws-1',
  modeDisabled: false,
};

describe('resolveFileCrumbControls', () => {
  const defaultArtifact = <span data-testid="default-artifact" />;
  const defaultTools = <span data-testid="default-tools" />;
  const defaults = { defaultArtifact, defaultTools };

  it('hides artifact and tools on mobile non-editing HTML views and on unbridged documents', () => {
    expect(
      resolveFileCrumbControls({ ...base, ...defaults, isMobile: true, htmlDocState: { kind: 'current', path: 'a.html' } }),
    ).toEqual({ artifact: null, tools: null });
    expect(
      resolveFileCrumbControls({ ...base, ...defaults, htmlDocState: { kind: 'unbridged', currentUrl: null } }),
    ).toEqual({ artifact: null, tools: null });
  });

  it('on a linked document hides the artifact and binds the bot chip and CommentTools to the linked path', () => {
    const { artifact, tools } = resolveFileCrumbControls({
      ...base,
      ...defaults,
      htmlDocState: { kind: 'linked', path: 'reports/linked.html' },
      tabId: 'tab-2',
      workspaceId: 'ws-2',
      modeDisabled: true,
    });

    expect(artifact).toBeNull();
    expect(React.isValidElement(tools)).toBe(true);
    const [chip, element] = React.Children.toArray(
      (tools as React.ReactElement<{ children: React.ReactNode }>).props.children,
    ) as [React.ReactElement, React.ReactElement];
    expect(chip.type).toBe(FileBotChip);
    expect(chip.props).toMatchObject({ workspaceId: 'ws-2', path: 'reports/linked.html' });
    expect(element.type).toBe(CommentTools);
    expect(element.props).toMatchObject({
      tabId: 'tab-2',
      workspaceId: 'ws-2',
      target: { kind: 'file', path: 'reports/linked.html' },
      ui: stubUi,
      variant: 'crumb',
      modeDisabled: true,
    });
  });

  it('falls back to the defaults for current HTML, mobile editing (viewer other) and non-HTML files', () => {
    const fallback = { artifact: defaultArtifact, tools: defaultTools };
    expect(
      resolveFileCrumbControls({ ...base, ...defaults, htmlDocState: { kind: 'current', path: 'a.html' } }),
    ).toEqual(fallback);
    expect(
      resolveFileCrumbControls({ ...base, ...defaults, isMobile: true, isEditing: true, viewer: 'other' }),
    ).toEqual(fallback);
    expect(
      resolveFileCrumbControls({ ...base, ...defaults, isMobile: true, viewer: 'markdown', comments: null, hasCommentsPath: false }),
    ).toEqual(fallback);
  });
});
