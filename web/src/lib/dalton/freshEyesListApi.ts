import { api } from '@/api/client';

export const FRESH_EYES_API_PREFIX = '/api/v1/dalton/fresh-eyes';

export type FreshEyesStatus =
  | 'in_progress'
  | 'completed'
  | 'cancelled'
  | 'interrupted'
  | 'error';

export type FreshEyesErrorType = 'credit_stop' | 'timeout' | 'interrupted' | 'error';

export interface FreshEyesError {
  type: FreshEyesErrorType | string;
  message: string;
}

export type FreshEyesAttachmentKind = 'image' | 'pdf' | 'text' | 'unsupported';

export interface FreshEyesAttachmentOption {
  index: number;
  name: string;
  mime_type: string;
  size: number;
  kind: FreshEyesAttachmentKind;
}

export interface FreshEyesOptionsResponse {
  question: string;
  turn_model: string | null;
  attachments: FreshEyesAttachmentOption[];
  claude_code_available: boolean;
}

export interface FreshEyesProcessItem {
  type: 'reasoning' | 'tool_call';
  id?: string;
  content?: string;
  name?: string;
  args?: Record<string, unknown>;
  status?: 'running' | 'done' | 'error';
  result_preview?: string;
}

export type FreshEyesSource = Record<string, unknown>;

export interface FreshEyesRecord {
  fresh_eyes_id: string;
  parent_thread_id: string;
  parent_response_id: string;
  parent_turn_index: number;
  user_id: string;
  question: string;
  question_modified: boolean;
  attachment_refs: Array<{ index?: number; name?: string; mime_type?: string; size?: number; kind?: string }>;
  model_name: string;
  reasoning_effort: string | null;
  current_attempt_id: string;
  status: FreshEyesStatus;
  reply_text: string;
  process_items: FreshEyesProcessItem[];
  sources: FreshEyesSource[];
  error: FreshEyesError | null;
  usage: Record<string, unknown> | null;
  created_at: string;
  completed_at: string | null;
}

export interface CreateFreshEyesRequest {
  parent_thread_id: string;
  parent_response_id: string;
  question: string;
  model_name: string;
  reasoning_effort: string | null;
  attachment_indexes: number[];
}

export interface FreshEyesRunEndPayload {
  fresh_eyes_id: string;
  attempt_id: string;
  status: FreshEyesStatus;
  reply_text?: string;
  error: FreshEyesError | null;
}

/**
 * Lightweight list request kept separate from SSE/stream plumbing so the main
 * chat bundle never pulls in the stream parser.
 */
export async function listFreshEyes(parentThreadId: string): Promise<FreshEyesRecord[]> {
  const { data } = await api.get<{ items?: FreshEyesRecord[] }>(FRESH_EYES_API_PREFIX, {
    params: { parent_thread_id: parentThreadId },
  });
  return Array.isArray(data?.items) ? data.items : [];
}
