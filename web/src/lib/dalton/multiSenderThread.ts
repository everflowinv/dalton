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
  /** Thread this hold belongs to; ignored when the view moves to another thread. */
  threadId: string;
  /** Run id reported by `/status` when this hold was recorded, if any. */
  runId: string | null;
  canSend: boolean;
  sender: { user_id: string; name?: string | null } | null;
}

export interface MultiSenderResult {
  view: SharedThreadView | undefined;
  othersTurn: (MessageSender & { waiting: boolean }) | null;
}

/**
 * Derive upstream's `SharedThreadView` (captions/rewrite guards) and
 * `othersTurn` (wait hint + send lock) for Dalton threads when upstream
 * `useSharedEntry` is absent.
 *
 * Captions and wait hints are intentionally separate:
 * - Captions (`view`) activate ONLY when `messages` contain more than one
 *   distinct sender (so a colleague opening an owner-only thread sees no captions).
 * - Wait hint (`othersTurn`) activates whenever another member's turn holds
 *   the current thread, preferring `/status`'s `activeTurnHold.sender` over the
 *   last sender seen in history.
 */
export function useDaltonMultiSenderView(
  active: boolean,
  messages: readonly ChatMessage[],
  user: User | null | undefined,
  streaming: boolean,
  waitsOnAnswer: boolean,
  activeTurnHold?: ActiveTurnHold | null,
  threadId?: string | null,
): MultiSenderResult {
  const queryClient = useContext(QueryClientContext);
  const { hasCapability } = useCapabilities({ enabled: active && isDaltonAuth });
  const enabled = active && isDaltonAuth && Boolean(user?.user_id) && hasCapability('colleague_sharing');
  const meId = enabled ? user!.user_id : null;

  const holdMatchesThread = Boolean(
    activeTurnHold &&
      (!threadId || (threadId !== '__default__' && activeTurnHold.threadId === threadId)),
  );
  const heldByOther = Boolean(
    meId &&
      holdMatchesThread &&
      activeTurnHold!.canSend === false &&
      activeTurnHold!.sender?.user_id !== meId,
  );

  const hasMultipleSenders = useMemo(() => {
    if (!meId) return false;
    const senders = new Set<string>();
    for (const m of messages) {
      if (m.role !== 'user' || m.provenance) continue;
      const uid = m.sender?.userId;
      if (uid) {
        senders.add(uid);
        if (senders.size > 1) return true;
      }
    }
    return false;
  }, [meId, messages]);

  const running = streaming || waitsOnAnswer || heldByOther;
  const needTurns = Boolean(meId && (hasMultipleSenders || running));

  const turns = useMemo(
    () => (needTurns && meId ? threadTurns(messages, meId, streaming || waitsOnAnswer) : null),
    [needTurns, meId, messages, streaming, waitsOnAnswer],
  );
  const lastOthersTurn = turns?.lastOthersTurn ?? -1;
  const ownKey = turns ? [...turns.ownTurns].sort((a, b) => a - b).join(',') : '';

  const teamData =
    needTurns && queryClient
      ? queryClient.getQueryData<TeamWorkspacesResponse>(queryKeys.workspaces.team())
      : undefined;

  const namesAndAvatars = useMemo(() => {
    const avatars: Record<string, string | null> = {};
    const names: Record<string, string | null> = {};
    const emails: Record<string, string | null> = {};
    if (!needTurns || !user) return { avatars, names, emails };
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
    if (holdMatchesThread && activeTurnHold?.sender?.user_id) {
      const s = activeTurnHold.sender;
      if (names[s.user_id] == null && s.name) names[s.user_id] = s.name;
      if (avatars[s.user_id] === undefined) avatars[s.user_id] = null;
    }
    if (avatars[user.user_id] === undefined) avatars[user.user_id] = user.avatar_url ?? null;
    if (names[user.user_id] === undefined) names[user.user_id] = user.name ?? null;
    if (emails[user.user_id] === undefined) emails[user.user_id] = user.email ?? null;
    return { avatars, names, emails };
  }, [needTurns, user, teamData, messages, holdMatchesThread, activeTurnHold]);

  const view = useMemo<SharedThreadView | undefined>(() => {
    if (!hasMultipleSenders || !user) return undefined;
    return {
      me: { userId: user.user_id, name: user.name ?? null },
      avatars: namesAndAvatars.avatars,
      names: namesAndAvatars.names,
      emails: namesAndAvatars.emails,
      lastOthersTurn,
      ownTurns: new Set(ownKey ? ownKey.split(',').map(Number) : []),
    };
  }, [hasMultipleSenders, user, namesAndAvatars, lastOthersTurn, ownKey]);

  const othersTurn = useMemo<MultiSenderResult['othersTurn']>(() => {
    if (!meId) return null;
    // Prefer the current turn's sender from `/status` over the last sender in history.
    if (heldByOther) {
      const uid = activeTurnHold?.sender?.user_id ?? '';
      const rawName = activeTurnHold?.sender?.name ?? (uid ? namesAndAvatars.names[uid] : null) ?? null;
      return { userId: uid, name: rawName, waiting: !streaming && waitsOnAnswer };
    }
    if (turns?.othersTurn && turns.othersTurn.userId !== meId) {
      return {
        ...turns.othersTurn,
        name: turns.othersTurn.name ?? namesAndAvatars.names[turns.othersTurn.userId] ?? null,
        waiting: !streaming && waitsOnAnswer,
      };
    }
    return null;
  }, [meId, heldByOther, activeTurnHold, namesAndAvatars, streaming, waitsOnAnswer, turns]);

  return { view, othersTurn };
}
