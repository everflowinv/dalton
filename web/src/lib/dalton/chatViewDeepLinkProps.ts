import type { PackTarget } from '@/packs/slots/filePanel';

/**
 * Optional deep-link context forwarded from `ChatView` through `PackChatProviders`
 * to pack chat providers. Kept in Dalton so `src/packs/slots/chatView.ts` stays a
 * 1–2 line hook.
 */
export interface ChatViewDeepLinkProps {
  active?: boolean;
  workspaceId?: string | null;
  offered?: boolean;
  onOpenPackTab?: (target: PackTarget) => void;
}
