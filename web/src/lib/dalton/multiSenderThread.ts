import { useContext, useMemo } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCapabilities } from '@/hooks/useCapabilities';
import { queryKeys } from '@/lib/queryKeys';
import type { TeamWorkspacesResponse } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { threadTurns, type SharedThreadView } from '@/pages/ChatAgent/session/sharedThread';
import type { User } from '@/types/api';
import type { ChatMessage, MessageSender } from '@/types/chat';

export interface ActiveTurnHold {
  canSend: boolean;
  sender: { user_id: string; name?: string | null } | null;
}

export interface MultiSenderResult {
  view: SharedThreadView | undefined;
  othersTurn: (MessageSender & { waiting: boolean }) | null;
}

/**
 * Derive upstream's `SharedThreadView` and `othersTurn` for Dalton multi-sender
 * threads (when upstream `useSharedEntry` is absent).
 *
 * Activates ONLY once another user's `sender` appears in `messages` OR when
 * `/status` reports `can_send === false`. Single-sender threads return
 * `{ view: undefined, othersTurn: null }` so their UI stays completely unchanged.
 *
 * Avatars and names come strictly from `message.sender`, `activeTurnHold.sender`,
 * the current user, and the already-cached team list — no extra requests.
 */
export function useDaltonMultiSenderView(
  active: boolean,
  messages: readonly ChatMessage[],
  user: User | null | undefined,
  streaming: boolean,
  waitsOnAnswer: boolean,
  activeTurnHold?: ActiveTurnHold | null,
): MultiSenderResult {
  const queryClient = useContext(QueryClientContext);
  const { hasCapability } = useCapabilities({ enabled: active && isDaltonAuth });
  const enabled = active && isDaltonAuth && Boolean(user?.user_id) && hasCapability('colleague_sharing');
  const meId = enabled ? user!.user_id : null;

  const heldByOther = Boolean(
    meId &&
      activeTurnHold &&
      activeTurnHold.canSend === false &&
      activeTurnHold.sender?.user_id !== meId,
  );

  const hasOtherSender = useMemo(() => {
    if (!meId) return false;
    for (const m of messages) {
      if (m.role === 'user' && m.sender?.userId && m.sender.userId !== meId) {
        return true;
      }
    }
    return false;
  }, [meId, messages]);

  const multiActive = Boolean(meId && (hasOtherSender || heldByOther));
  const running = streaming || waitsOnAnswer || heldByOther;

  const turns = useMemo(
    () => (multiActive && meId ? threadTurns(messages, meId, running) : null),
    [multiActive, meId, messages, running],
  );
  const lastOthersTurn = turns?.lastOthersTurn ?? -1;
  const ownKey = turns ? [...turns.ownTurns].sort((a, b) => a - b).join(',') : '';

  const teamData =
    multiActive && queryClient
      ? queryClient.getQueryData<TeamWorkspacesResponse>(queryKeys.workspaces.team())
      : undefined;

  const view = useMemo<SharedThreadView | undefined>(() => {
    if (!multiActive || !user) return undefined;
    const avatars: Record<string, string | null> = {};
    const names: Record<string, string | null> = {};
    const emails: Record<string, string | null> = {};
    for (const member of teamData?.members ?? []) {
      avatars[member.user_id] = member.avatar_url ?? null;
      names[member.user_id] = member.display_name || member.name || member.email || null;
      emails[member.user_id] = member.email ?? null;
    }
    for (const m of messages) {
      if (m.role !== 'user') continue;
      const s = m.sender;
      if (!s?.userId) continue;
      if (names[s.userId] == null && s.name) names[s.userId] = s.name;
      if (avatars[s.userId] === undefined) avatars[s.userId] = null;
    }
    if (activeTurnHold?.sender?.user_id) {
      const s = activeTurnHold.sender;
      if (names[s.user_id] == null && s.name) names[s.user_id] = s.name;
      if (avatars[s.user_id] === undefined) avatars[s.user_id] = null;
    }
    if (avatars[user.user_id] === undefined) avatars[user.user_id] = user.avatar_url ?? null;
    if (names[user.user_id] === undefined) names[user.user_id] = user.name ?? null;
    if (emails[user.user_id] === undefined) emails[user.user_id] = user.email ?? null;
    return {
      me: { userId: user.user_id, name: user.name ?? null },
      avatars,
      names,
      emails,
      lastOthersTurn,
      ownTurns: new Set(ownKey ? ownKey.split(',').map(Number) : []),
    };
  }, [multiActive, user, teamData, messages, activeTurnHold, lastOthersTurn, ownKey]);

  const othersTurn = useMemo<MultiSenderResult['othersTurn']>(() => {
    if (!multiActive) return null;
    if (turns?.othersTurn) {
      return {
        ...turns.othersTurn,
        name: turns.othersTurn.name ?? view?.names[turns.othersTurn.userId] ?? null,
        waiting: !streaming && waitsOnAnswer,
      };
    }
    if (heldByOther) {
      const uid = activeTurnHold?.sender?.user_id ?? '';
      const rawName = activeTurnHold?.sender?.name ?? (uid ? view?.names[uid] : null) ?? null;
      return { userId: uid, name: rawName, waiting: false };
    }
    return null;
  }, [multiActive, turns, view, streaming, waitsOnAnswer, heldByOther, activeTurnHold]);

  return { view, othersTurn };
}
