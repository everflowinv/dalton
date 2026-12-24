import type { CommentSendStore } from '@/pages/ChatAgent/components/artifactComments/commentSendStore';
import type { CommentUi } from '@/pages/ChatAgent/components/viewers/html/comments/useCommentUi';

export const EMPTY_SENDS: CommentSendStore = {
  get: () => undefined,
  sending: () => {},
  taken: () => {},
  refused: () => {},
  clear: () => {},
  release: () => false,
};

export function makeMinimalCommentUi(): CommentUi {
  return {
    modeTab: null,
    setMode: () => {},
    listTab: null,
    setList: () => {},
    draftTabs: new Set<string>(),
    showDraft: () => {},
    focus: null,
    requestFocus: () => {},
    focusHandled: () => {},
    takesWords: () => false,
    commentOnWords: () => {},
    registerWordsTaker: () => () => {},
    askInChat: null,
    docOf: (_tabId, opened) => opened,
    showDoc: () => {},
    sends: EMPTY_SENDS,
  };
}
