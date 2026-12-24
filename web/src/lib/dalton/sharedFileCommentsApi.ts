/**
 * API client, cache helpers, and pure rules for colleague comments on shared
 * files (`/api/v1/dalton/shared-files/{artifact_id}/comments`).
 */
import { api } from '@/api/client';
import { apiErrorStatus } from '@/api/errors';
import { randomUUID } from '@/lib/randomUUID';
import type { ArtifactComment, ArtifactCommentAnchor } from '@/types/api';

export const SHARED_COMMENTS_POLL_MS = 20_000;
export const SHARED_COMMENTS_WORKING_POLL_MS = 3_000;
export const SHARED_COMMENT_FOR_AGENT_PREF_KEY = 'shared_comment_for_agent';

export interface SharedFileComment extends ArtifactComment {
  version_seq: number;
  created_by_name?: string | null;
  can_edit_message_id?: string | null;
  can_resolve?: boolean;
  can_delete?: boolean;
  agent_working?: boolean;
}

export interface SharedFileCommentListResponse {
  comments: SharedFileComment[];
  can_ask_agent: boolean;
  claude_code_available: boolean;
}

export interface CreateSharedFileCommentRequest {
  anchor: ArtifactCommentAnchor;
  body: string;
  title?: string | null;
  request_key?: string;
  ask_agent?: boolean;
  model_name?: string;
  reasoning_effort?: string | null;
}

export interface AddSharedFileCommentMessageRequest {
  body: string;
  request_key?: string;
  ask_agent?: boolean;
  model_name?: string;
  reasoning_effort?: string | null;
}

export interface EditSharedFileCommentMessageRequest {
  body: string;
}

export interface UpdateSharedFileCommentRequest {
  status: 'open' | 'resolved';
}

function commentsBase(artifactId: string): string {
  return `/api/v1/dalton/shared-files/${encodeURIComponent(artifactId)}/comments`;
}

export async function listSharedFileComments(
  artifactId: string,
  signal?: AbortSignal,
): Promise<SharedFileCommentListResponse> {
  const { data } = await api.get<SharedFileCommentListResponse>(commentsBase(artifactId), { signal });
  return {
    comments: Array.isArray(data?.comments) ? data.comments : [],
    can_ask_agent: Boolean(data?.can_ask_agent),
    claude_code_available: Boolean(data?.claude_code_available),
  };
}

export async function createSharedFileComment(
  artifactId: string,
  body: CreateSharedFileCommentRequest,
): Promise<SharedFileComment> {
  const { data } = await api.post<SharedFileComment>(commentsBase(artifactId), body);
  return data;
}

export async function addSharedFileCommentMessage(
  artifactId: string,
  commentId: string,
  body: AddSharedFileCommentMessageRequest,
): Promise<SharedFileComment> {
  const { data } = await api.post<SharedFileComment>(
    `${commentsBase(artifactId)}/${encodeURIComponent(commentId)}/messages`,
    body,
  );
  return data;
}

export async function editSharedFileCommentMessage(
  artifactId: string,
  commentId: string,
  messageId: string,
  body: EditSharedFileCommentMessageRequest,
): Promise<SharedFileComment> {
  const { data } = await api.patch<SharedFileComment>(
    `${commentsBase(artifactId)}/${encodeURIComponent(commentId)}/messages/${encodeURIComponent(messageId)}`,
    body,
  );
  return data;
}

export async function updateSharedFileCommentStatus(
  artifactId: string,
  commentId: string,
  body: UpdateSharedFileCommentRequest,
): Promise<SharedFileComment> {
  const { data } = await api.patch<SharedFileComment>(
    `${commentsBase(artifactId)}/${encodeURIComponent(commentId)}`,
    body,
  );
  return data;
}

export async function deleteSharedFileComment(artifactId: string, commentId: string): Promise<void> {
  await api.delete(`${commentsBase(artifactId)}/${encodeURIComponent(commentId)}`);
}

export function isAccessLostError(err: unknown): boolean {
  const status = apiErrorStatus(err);
  return status === 403 || status === 404;
}

export function isSharedCommentWorking(comment: ArtifactComment): boolean {
  return Boolean((comment as SharedFileComment).agent_working);
}

export function hasWorkingSharedComment(data?: SharedFileCommentListResponse): boolean {
  return Boolean(data?.comments?.some((c) => c.agent_working === true));
}

export function sharedCommentsRefetchInterval(
  data: SharedFileCommentListResponse | undefined,
  error: unknown,
): number | false {
  if (isAccessLostError(error)) return false;
  return hasWorkingSharedComment(data) ? SHARED_COMMENTS_WORKING_POLL_MS : SHARED_COMMENTS_POLL_MS;
}

export function upsertSharedFileComment(
  current: SharedFileCommentListResponse | undefined,
  saved: SharedFileComment,
): SharedFileCommentListResponse {
  const existing = current?.comments ?? [];
  const next = existing.some((c) => c.comment_id === saved.comment_id)
    ? existing.map((c) => (c.comment_id === saved.comment_id ? saved : c))
    : [...existing, saved];
  next.sort((a, b) => a.number - b.number);
  return {
    comments: next,
    can_ask_agent: current?.can_ask_agent ?? false,
    claude_code_available: current?.claude_code_available ?? false,
  };
}

export function removeSharedFileComment(
  current: SharedFileCommentListResponse | undefined,
  commentId: string,
): SharedFileCommentListResponse {
  return {
    comments: (current?.comments ?? []).filter((c) => c.comment_id !== commentId),
    can_ask_agent: current?.can_ask_agent ?? false,
    claude_code_available: current?.claude_code_available ?? false,
  };
}

export function readBooleanPreference(raw: unknown): boolean {
  return raw === true;
}

export interface RequestKeyTracker {
  keyFor: (slot: string, fingerprint: string) => string;
  /** Clears only when `key` is still the active entry for `slot`. */
  clear: (slot: string, key: string) => void;
}

/**
 * Reuse one `request_key` while retrying the same submission after a failure;
 * rotate to a new key when the content/options change or after success.
 */
export function createRequestKeyTracker(generate: () => string = randomUUID): RequestKeyTracker {
  const entries = new Map<string, { fingerprint: string; key: string }>();
  return {
    keyFor(slot, fingerprint) {
      const held = entries.get(slot);
      if (held && held.fingerprint === fingerprint) return held.key;
      const key = generate();
      entries.set(slot, { fingerprint, key });
      return key;
    },
    clear(slot, key) {
      const held = entries.get(slot);
      if (held && held.key === key) entries.delete(slot);
    },
  };
}
