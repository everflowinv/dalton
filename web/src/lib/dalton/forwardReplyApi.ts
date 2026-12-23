import { api, ApiError } from '@/api/client';
import type { DaltonChannelPlatform } from '@/pages/Settings/utils/daltonApi';

export type ForwardReplyPlatform = Extract<DaltonChannelPlatform, 'feishu' | 'discord' | 'weixin'>;
export type ForwardReplyStatus = 'sent' | 'partial' | 'failed' | 'unknown';

export interface ForwardReplyRequest {
  thread_id: string;
  response_id: string;
  platform: ForwardReplyPlatform;
  request_id: string;
  fresh_eyes_id?: string;
}

export interface ForwardReplyResponse {
  status: ForwardReplyStatus;
  code: string | null;
}

const VALID_STATUSES = new Set<string>(['sent', 'partial', 'failed', 'unknown']);

function parseForwardReplyBody(data: unknown): ForwardReplyResponse | null {
  if (!data || typeof data !== 'object') return null;
  const record = data as { status?: unknown; code?: unknown };
  if (typeof record.status !== 'string' || !VALID_STATUSES.has(record.status)) return null;
  return {
    status: record.status as ForwardReplyStatus,
    code: typeof record.code === 'string' ? record.code : null,
  };
}

/**
 * Forward a replayed assistant reply to the caller's linked DM on `platform`.
 *
 * The backend returns `{ status, code }` on HTTP 4xx/409 responses as well, so
 * those are parsed and resolved as normal results rather than thrown.
 */
export async function forwardReply(body: ForwardReplyRequest): Promise<ForwardReplyResponse> {
  try {
    const { data } = await api.post<ForwardReplyResponse>(
      '/api/v1/dalton/channels/forward-reply',
      body,
    );
    return parseForwardReplyBody(data) ?? { status: 'failed', code: null };
  } catch (err) {
    if (
      err instanceof ApiError &&
      err.response &&
      err.response.status >= 400 &&
      err.response.status < 500
    ) {
      const parsed = parseForwardReplyBody(err.response.data);
      if (parsed) return parsed;
    }
    throw err;
  }
}
