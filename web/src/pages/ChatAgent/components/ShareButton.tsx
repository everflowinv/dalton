import { useState } from 'react'; // DALTON-HOOK(external-share-guard)
import { Share2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
// DALTON-HOOK(external-share-guard): hide share trigger for external members unless an active share exists to close, and gate unknown identity fail-closed
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useSharedLinks } from '@/hooks/useShareLink';
import { useCanPublishKnowledge } from '@/hooks/useKnowledge'; // DALTON-HOOK(company-knowledge)
import { useThreadShareStatus } from '../hooks/useThreadShareStatus';
import { ThreadSharePanel } from './ThreadSharePanel';

interface ThreadShareProps {
  threadId: string;
  /** The workspace whose shared files the popover lists; null hides the list. */
  workspaceId?: string | null;
  /** A bot's conversation, which cannot be published. */
  botConversation?: boolean;
  // DALTON-HOOK(external-share-guard): pass popover open state for identity revalidation
  open?: boolean;
  // DALTON-HOOK(company-knowledge): colleague who started a thread sees only the KB publish row
  knowledgeOnly?: boolean;
}

/**
 * The share popover's body, for a `Popover` whose trigger or anchor is the
 * caller's: this file's button, or a phone header's overflow menu.
 */
export function ThreadSharePopoverContent({ threadId, workspaceId = null, botConversation = false, open, knowledgeOnly = false }: ThreadShareProps) {
  return (
    <PopoverContent
      align="end"
      sideOffset={8}
      collisionPadding={8}
      // DALTON-HOOK(mobile-web): keep 8px from viewport edges; cap popover width and available height with scrolling across all viewport widths
      className="w-80 max-w-[calc(100vw-16px)] max-h-(--radix-popover-content-available-height) overflow-y-auto p-0 rounded-lg shadow-lg"
      style={{
        backgroundColor: 'var(--color-bg-elevated, var(--color-bg-card))',
        borderColor: 'var(--color-border-muted)',
      }}
    >
      <ThreadSharePanel
        key={threadId}
        threadId={threadId}
        workspaceId={workspaceId}
        botConversation={botConversation}
        open={open}
        knowledgeOnly={knowledgeOnly} // DALTON-HOOK(company-knowledge)
      />
    </PopoverContent>
  );
}

/**
 * ShareButton -- Toggle public sharing for a thread, with permission controls.
 * Shows a popover with share toggle, URL copy, and permission checkboxes.
 */
export default function ShareButton({
  initialIsShared = false, ...share
}: ThreadShareProps & { initialIsShared?: boolean }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false); // DALTON-HOOK(external-share-guard)
  // The thread's cached status, shared with every share panel; the thread
  // load's answer stands in until it arrives.
  const canPublishKb = useCanPublishKnowledge(); // DALTON-HOOK(company-knowledge)
  const { data } = useThreadShareStatus(share.threadId, { enabled: !share.knowledgeOnly }); // DALTON-HOOK(company-knowledge)
  const isShared = !share.knowledgeOnly && (data ? data.is_shared === true : initialIsShared); // DALTON-HOOK(company-knowledge)
  // DALTON-HOOK(external-share-guard): external members may create public thread shares; unknown identity stays disabled unless stopping an active share
  const identity = useCallerIdentity();
  const isIdentityUnknown = identity.status !== 'ready';
  const { data: sharedLinks } = useSharedLinks(
    isIdentityUnknown && !share.knowledgeOnly ? (share.workspaceId ?? null) : null, // DALTON-HOOK(company-knowledge)
  );
  const hasActiveShare = isShared || Boolean(sharedLinks?.length);

  const triggerDisabled = isIdentityUnknown && !hasActiveShare;
  if (share.knowledgeOnly && !canPublishKb) return null; // DALTON-HOOK(company-knowledge)

  // Radix owns dismissal: Escape and an outside press close it, and a keyboard
  // close hands focus back to the trigger.
  return (
    <Popover open={open} onOpenChange={(next) => { if (!triggerDisabled || !next) setOpen(next); }}>
      <PopoverTrigger asChild>
        {/* Sized as the files toggle beside it is: the panel's own button
            size on desktop, a touch target on mobile. */}
        <button
          type="button"
          disabled={triggerDisabled}
          // DALTON-HOOK(mobile-web): ensure mobile share icon button clears 44px touch target
          className="tap-target transition-colors p-2 rounded-md md:p-1.5 md:rounded-[4px] enabled:hover:bg-(--color-border-muted) data-[state=open]:bg-(--color-border-muted) disabled:cursor-not-allowed"
          style={{
            color: isShared ? 'var(--color-accent-primary)' : 'var(--color-text-primary)',
            // DALTON-HOOK(external-share-guard): dim trigger when identity is unconfirmed and no active share exists
            opacity: triggerDisabled ? 0.5 : 1,
          }}
          title={triggerDisabled ? t('filePanel:share.confirmingIdentity') : t('filePanel:share.shareConversation')}
        >
          <Share2 className="size-5 md:size-4" />
        </button>
      </PopoverTrigger>
      {/* DALTON-HOOK(external-share-guard): pass popover open state for identity revalidation */}
      <ThreadSharePopoverContent {...share} open={open} />
    </Popover>
  );
}
