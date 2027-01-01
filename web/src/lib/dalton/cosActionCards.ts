/**
 * Dalton Chief-of-Staff action card projections shared by live-stream and
 * history-replay interrupt handlers (`fromLiveEvent.ts` / `fromHistoryEvent.ts`).
 */

import {
  secretaryActionCard,
  workspaceCard,
} from '@/pages/ChatAgent/session/interrupts/requestCards';
import type { SecretaryActionProposalState, WorkspaceProposalState } from '@/types/chat';
import type { ActionRequest } from '@/types/sse';

const LEGACY_SCOPE_CHANGED_ERROR = '情况已变化，请重新发起';

/** Whether a pre-upgrade `create_workspace` or `archive_workspace` interrupt
 *  lacks `tool_call_id` and must settle directly as terminal `scope_changed`. */
export function isLegacyMissingToolCallId(
  actionType: 'create_workspace' | SecretaryActionProposalState['actionType'],
  request: ActionRequest,
): boolean {
  const hasToolCallId = typeof request.tool_call_id === 'string' && request.tool_call_id.length > 0;
  return (actionType === 'create_workspace' || actionType === 'archive_workspace') && !hasToolCallId;
}

/** Build a `create_workspace` proposal card with duplicate-guard, computer
 *  snapshot, `tool_call_id`, and legacy `scope_changed` terminal state. */
export function buildCosWorkspaceCard(
  request: ActionRequest,
  interruptId?: string,
): WorkspaceProposalState {
  const legacy = isLegacyMissingToolCallId('create_workspace', request);
  return {
    ...workspaceCard(request, interruptId),
    duplicate_workspace_id: request.duplicate_workspace_id,
    duplicate_workspace_name: request.duplicate_workspace_name,
    duplicate_check_unavailable: request.duplicate_check_unavailable,
    computer_id: request.computer_id,
    computer_name: request.computer_name,
    computer_is_own_machine: request.computer_is_own_machine,
    bootstrap_cloud_primary: request.bootstrap_cloud_primary,
    tool_call_id: request.tool_call_id,
    status: legacy ? 'failed' : 'pending',
    ...(legacy
      ? {
          failure_code: 'scope_changed',
          failure_error: LEGACY_SCOPE_CHANGED_ERROR,
        }
      : {}),
  };
}

/** Build a secretary action proposal card (`delete_workspace`, `stop_workspace`,
 *  `delete_thread`, `archive_workspace`) with computer snapshot, `tool_call_id`,
 *  and legacy `scope_changed` terminal state for pre-upgrade archive cards. */
export function buildCosSecretaryActionCard(
  actionType: SecretaryActionProposalState['actionType'],
  request: ActionRequest,
  interruptId?: string,
): SecretaryActionProposalState {
  const legacy = isLegacyMissingToolCallId(actionType, request);
  return {
    ...secretaryActionCard(actionType, request, interruptId),
    computer_id: request.computer_id,
    computer_name: request.computer_name,
    expected_workspaces: Array.isArray(request.expected_workspaces)
      ? request.expected_workspaces
      : undefined,
    tool_call_id: request.tool_call_id,
    status: legacy ? 'failed' : 'pending',
    ...(legacy
      ? {
          failure_code: 'scope_changed',
          failure_error: LEGACY_SCOPE_CHANGED_ERROR,
        }
      : {}),
  };
}
