import type { ArtifactComment, ArtifactCommentMessage } from '@/types/api';
import type { CardMoves } from '@/pages/ChatAgent/components/artifactComments/commentModel';

/** What a `calls`-backed comment store lets this person do to a comment, beyond replying. */
export interface CommentCardCalls {
  editMessageId: (comment: ArtifactComment) => string | null;
  canResolve: (comment: ArtifactComment) => boolean;
  canDelete: (comment: ArtifactComment) => boolean;
  edit: (comment: ArtifactComment, messageId: string, body: string) => Promise<unknown>;
  setStatus: (comment: ArtifactComment, status: 'open' | 'resolved') => Promise<unknown>;
  remove: (comment: ArtifactComment) => Promise<unknown>;
}

/** The message this person may edit now; none once the comment is resolved or the surface only reads. */
export function callsEditable(card: CommentCardCalls | null, comment: ArtifactComment, readOnly = false): ArtifactCommentMessage | null {
  if (!card || readOnly || comment.status === 'resolved') return null;
  const id = card.editMessageId(comment);
  return comment.messages.find((m) => m.message_id === id) ?? null;
}

/** The card's moves under `calls`. An empty `menu` with `resolve` draws the ✓ alone. */
export function callsMoves(
  card: CommentCardCalls | null,
  comment: ArtifactComment,
  { readOnly = false, canEdit, reply }: { readOnly?: boolean; canEdit: boolean; reply: boolean },
): CardMoves {
  const resolve = !readOnly && !!card?.canResolve(comment);
  const menu: NonNullable<CardMoves['menu']> = [];
  if (canEdit) menu.push('edit');
  if (resolve && comment.status === 'resolved') menu.push('reopen');
  if (!readOnly && card?.canDelete(comment)) menu.push('delete');
  return { menu: menu.length > 0 || resolve ? menu : null, sendNow: null, reply, resolve };
}
