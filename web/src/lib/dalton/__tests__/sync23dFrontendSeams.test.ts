import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import { SideChatSession } from '@/pages/ChatAgent/components/filePanel/sideChat';
import { attachmentSendParts } from '@/pages/ChatAgent/utils/fileUpload';
import * as attachmentUpload from '@/pages/ChatAgent/utils/attachmentUpload';
import { applyRestagedMeta } from '@/lib/dalton/chatUploadClient';
import {
  dispatchSendWithDraft,
  filterNonDraftOwnedSteers,
  mergeComposerDrafts,
  settleDroppedParkedSends,
  type UseComposerDraftResult,
} from '@/lib/dalton/chatDrafts';
import type { ComposerDraft, ComposerSend, ReadyAttachment, ReturnedDraft } from '@/components/ui/chat-input.types';

vi.mock('@/pages/ChatAgent/utils/attachmentUpload', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/pages/ChatAgent/utils/attachmentUpload')>()),
  discardAttachment: vi.fn(),
}));

describe('sync23d frontend seams', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('removeOpeningFile deletes staged file directly by attachment_id without removing chat_upload first, and reuses each cleanup entry', () => {
    const deleteSpy = vi.spyOn(api, 'delete').mockResolvedValue({ data: {} } as never);
    const largeFile = new File(['large'], 'deck.pdf', { type: 'application/pdf' });
    const stagedFile = new File(['small'], 'notes.txt', { type: 'text/plain' });
    const inlineFile = new File(['img'], 'chart.png', { type: 'image/png' });

    const ready: ReadyAttachment[] = [
      { file: largeFile, type: 'application/pdf', attachmentId: '', uploadId: 'up-1' },
      { file: stagedFile, type: 'text/plain', attachmentId: 'att-1' },
      { file: inlineFile, type: 'image/png', attachmentId: '', dataUrl: 'data:image/png;base64,AAA' },
    ];
    const { contexts, meta } = attachmentSendParts(ready);
    expect(meta[1].attachment_id).toBe('att-1');

    const side = new SideChatSession({
      workspaceId: 'ws-1',
      parentId: 'parent-1',
      message: 'Check attachments',
      additionalContext: [{ type: 'skills', name: 'finance' }, ...contexts],
      attachmentMeta: meta,
      options: {},
      liveContext: null,
    });

    // 1) Directly remove index 1 (staged 'att-1') BEFORE removing index 0 (chat_upload 'up-1')
    side.removeOpeningFile(1);
    expect(attachmentUpload.discardAttachment).toHaveBeenCalledTimes(1);
    expect(attachmentUpload.discardAttachment).toHaveBeenCalledWith('att-1');
    expect(deleteSpy).not.toHaveBeenCalled();
    expect(side.openingFiles?.map((f) => f.name)).toEqual(['deck.pdf', 'chart.png']);

    // 2) Now remove index 0 (chat_upload 'up-1') -> cancels upload_id='up-1'
    side.removeOpeningFile(0);
    expect(deleteSpy).toHaveBeenCalledTimes(1);
    expect(deleteSpy).toHaveBeenCalledWith('/api/v1/dalton/chat-uploads/up-1');
    expect(side.openingFiles?.map((f) => f.name)).toEqual(['chart.png']);

    // 3) Finally remove index 0 (inline dataUrl) without extra server cleanup calls
    side.removeOpeningFile(0);
    expect(deleteSpy).toHaveBeenCalledTimes(1);
    expect(attachmentUpload.discardAttachment).toHaveBeenCalledTimes(1);
    expect(side.openingFiles).toEqual([]);
    deleteSpy.mockRestore();
  });

  it('applyRestagedMeta skips chat_upload items and updates attachment_id and readyAt for restaged files', () => {
    const largeFile = new File(['large'], 'deck.pdf', { type: 'application/pdf' });
    const stagedFile = new File(['small'], 'notes.txt', { type: 'text/plain' });
    const { contexts, meta } = attachmentSendParts([
      { file: largeFile, type: 'application/pdf', attachmentId: '', uploadId: 'up-1' },
      { file: stagedFile, type: 'text/plain', attachmentId: 'att-old', readyAt: 100 },
    ]);
    const restaged = new Map([['att-old', { attachmentId: 'att-new', readyAt: 999 }]]);
    const updated = applyRestagedMeta(meta, contexts, restaged);

    expect(updated?.[0]).toEqual(meta[0]);
    expect(updated?.[1]).toMatchObject({
      name: 'notes.txt',
      attachment_id: 'att-new',
      readyAt: 999,
    });
  });

  it('mergeComposerDrafts combines two returned drafts in order', () => {
    const a: ComposerDraft = { text: 'first', files: [], mentions: [], commands: [] };
    const b: ComposerDraft = { text: 'second', files: [], mentions: [], commands: [] };
    expect(mergeComposerDrafts(null, a)).toBe(a);
    expect(mergeComposerDrafts(a, b)).toEqual({
      text: 'first\nsecond',
      files: [],
      mentions: [],
      commands: [],
      widgetSnapshots: [],
    });
  });

  it('settleDroppedParkedSends restores full ComposerDraft (including side-chat chips) and marks hostReturned', () => {
    const draft: ComposerDraft = {
      text: 'Summarize the side chat',
      files: [],
      mentions: [
        {
          kind: 'chip',
          source: 'side-chat',
          parentId: 'parent-1',
          sideId: 'side-42',
          bookmark: 'bm-1',
          throughTurn: 1,
          after: null,
          label: 'Side chat',
          snippet: 'Side chat ref',
        },
      ],
      commands: [],
    };
    let returned: ReturnedDraft | null = null;
    const setReturnedDraft = (action: ReturnedDraft | null | ((prev: ReturnedDraft | null) => ReturnedDraft | null)) => {
      returned = typeof action === 'function' ? action(returned) : action;
    };
    const onReturnedUnsent = vi.fn();
    const settleQueued = vi.fn();

    settleDroppedParkedSends(
      { modelOptions: { draft }, onReturnedUnsent, settleQueued },
      [],
      { returnDraft: true, setReturnedDraft },
    );

    expect(returned).toEqual(draft);
    expect(onReturnedUnsent).toHaveBeenCalledTimes(1);
    expect(settleQueued).toHaveBeenCalledWith(false);
  });

  it('dispatchSendWithDraft forwards lifecycle callbacks and drops draft only when copy is kept', () => {
    const dropDraft = vi.fn();
    const onSend = vi.fn().mockReturnValue(true);
    const submitWithDraft = vi.fn<UseComposerDraftResult['submitWithDraft']>((invoke, opts) => {
      opts?.onCopyKept?.(true);
      invoke(vi.fn(), vi.fn(), vi.fn(), vi.fn());
    });

    const dispatch = dispatchSendWithDraft(submitWithDraft, onSend, dropDraft);
    const taken: ComposerSend = {
      text: 'hello',
      files: [],
      mentions: [],
      commands: [],
      message: 'hello',
      modelOptions: { model: 'gpt-5', reasoningEffort: null, fastMode: null },
    };
    dispatch(taken, 1);

    expect(dropDraft).toHaveBeenCalledTimes(1);
    expect(submitWithDraft).toHaveBeenCalledWith(expect.any(Function), expect.objectContaining({ filesWithheld: true }));
    expect(onSend).toHaveBeenCalledWith(
      expect.objectContaining({
        modelOptions: expect.objectContaining({
          model: 'gpt-5',
          onAccepted: expect.any(Function),
          onHandedOff: expect.any(Function),
          onNotTaken: expect.any(Function),
          onReturnedUnsent: expect.any(Function),
        }),
      }),
    );
  });

  it('filterNonDraftOwnedSteers drops only draft-owned request keys', () => {
    const steers = [
      { request_key: 'rk-draft', content: 'from composer' },
      { request_key: 'rk-other', content: 'from other tab' },
      { content: 'no key' },
    ];
    expect(filterNonDraftOwnedSteers(steers, new Set(['rk-draft']))).toEqual([
      { request_key: 'rk-other', content: 'from other tab' },
      { content: 'no key' },
    ]);
  });
});
