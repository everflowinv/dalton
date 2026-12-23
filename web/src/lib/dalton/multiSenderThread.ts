import { useContext, useMemo } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCapabilities } from '@/hooks/useCapabilities';
import { queryKeys } from '@/lib/queryKeys';
import type { TeamWorkspacesResponse } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { threadTurns, type SharedThreadView } from '@/pages/ChatAgent/session/sharedThread';
import type { User } from '@/types/api';
import type { ChatMessage, MessageSender } from '@/types/chat';
import type { ActiveTurnHold } from './useActiveTurnHold';

export type { ActiveTurnHold };

export interface OthersTurnState extends MessageSender {
  waiting: boolean;
  /** True when `/status` explicitly lets the viewer send (workspace owner on a colleague's paused turn). */
  canSend?: boolean;
}

export interface MultiSenderResult {
  view: SharedThreadView | undefined;
  othersTurn: OthersTurnState | null;
}

/**
 * Derive upstream's `SharedThreadView` (rewrite/review/pause guards + captions)
 * and `othersTurn` (wait hint + send lock) for Dalton threads when upstream
 * `useSharedEntry` is absent.
 *
 * - Action guards (`view`) activate whenever ANY other sender appears in
 *   `messages` (even if only the owner has spoken so a colleague cannot edit,
 *   regenerate, or answer the owner's confirmation card).
 * - Captions (`view.hideCaptions`) show ONLY when more than one distinct
 *   sender appears in `messages`.
 * - Wait hint (`othersTurn`) follows `/status`'s `activeTurnHold` first
 *   (including `canSend: true` for the workspace owner on a colleague's paused
 *   turn, so history `waitsOnAnswer` never locks the owner out).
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
  const holdHasOtherSender = Boolean(
    meId &&
      holdMatchesThread &&
      activeTurnHold!.sender?.user_id !== meId &&
      (activeTurnHold!.canSend === false || activeTurnHold!.sender),
  );

  const senderSummary = useMemo(() => {
    if (!meId) return { hasOther: false, multi: false };
    const senders = new Set<string>();
    let hasOther = false;
    for (const m of messages) {
      if (m.role !== 'user' || m.provenance) continue;
      const uid = m.sender?.userId;
      if (!uid) continue;
      senders.add(uid);
      if (uid !== meId) hasOther = true;
    }
    return { hasOther, multi: senders.size > 1 };
  }, [meId, messages]);

  const needTurns = Boolean(meId && (senderSummary.hasOther || streaming || waitsOnAnswer || holdHasOtherSender));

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
    if (!senderSummary.hasOther || !user) return undefined;
    return {
      me: { userId: user.user_id, name: user.name ?? null },
      avatars: namesAndAvatars.avatars,
      names: namesAndAvatars.names,
      emails: namesAndAvatars.emails,
      lastOthersTurn,
      ownTurns: new Set(ownKey ? ownKey.split(',').map(Number) : []),
      hideCaptions: !senderSummary.multi,
    };
  }, [senderSummary.hasOther, senderSummary.multi, user, namesAndAvatars, lastOthersTurn, ownKey]);

  const othersTurn = useMemo<OthersTurnState | null>(() => {
    if (!meId) return null;
    // Prefer `/status`'s explicit hold & `canSend` over anything inferred from history.
    if (holdMatchesThread && activeTurnHold) {
      if (activeTurnHold.canSend) {
        const s = activeTurnHold.sender;
        if (!s?.user_id || s.user_id === meId) return null;
        return {
          userId: s.user_id,
          name: s.name ?? namesAndAvatars.names[s.user_id] ?? null,
          waiting: true,
          canSend: true,
        };
      }
      const uid = activeTurnHold.sender?.user_id ?? '';
      return {
        userId: uid,
        name: activeTurnHold.sender?.name ?? (uid ? namesAndAvatars.names[uid] : null) ?? null,
        waiting: activeTurnHold.waiting || (!streaming && waitsOnAnswer),
        canSend: false,
      };
    }
    if (turns?.othersTurn && turns.othersTurn.userId !== meId) {
      return {
        ...turns.othersTurn,
        name: turns.othersTurn.name ?? namesAndAvatars.names[turns.othersTurn.userId] ?? null,
        waiting: !streaming && waitsOnAnswer,
        canSend: false,
      };
    }
    return null;
  }, [meId, holdMatchesThread, activeTurnHold, namesAndAvatars, streaming, waitsOnAnswer, turns]);

  return { view, othersTurn };
}
