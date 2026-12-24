import React, { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Bot } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router';
import { Button } from '@/components/ui/button';
import { toast } from '@/components/ui/use-toast';
import { useAuth } from '@/contexts/AuthContext';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { resolveChatWorkspace } from '@/hooks/useHomeWorkspace';
import { shareLinkHref } from '@/pages/ChatAgent/utils/api/shareLinks';
import { ShareTopBarAction } from '@/pages/SharedChat/ShareTopBar';

export interface SharedAskAgentActionProps {
  kind: 'file' | 'thread';
  /** Share code from the route (`/a/<code>`, `/s/<code>`, or `/shared/<code>`), never a grant token. */
  code: string;
  variant: 'topbar' | 'footer';
}

/**
 * Full canonical share URL followed by a trailing space for `draftMessage`.
 * Always emits `/a/<code>` or `/s/<code>` even when opened from `/shared/<code>`.
 */
function buildSharedAskAgentDraft(kind: 'file' | 'thread', code: string): string {
  const href = kind === 'file' ? shareLinkHref(code) : `${window.location.origin}/s/${code}`;
  return `${href} `;
}

/**
 * Opens the caller's own Home conversation with the share link prefilled as an
 * unsent appended draft. Rendered only for confirmed, signed-in internal
 * members when `colleague_sharing` is enabled; anonymous visitors trigger no
 * extra identity or capability requests.
 */
export function SharedAskAgentAction(
  props: SharedAskAgentActionProps,
): React.ReactElement | null {
  const { isLoggedIn, userId } = useAuth();
  if (!props.code || !isLoggedIn || !userId) {
    return null;
  }
  return <SignedInAskAgentAction {...props} />;
}

function SignedInAskAgentAction({
  kind,
  code,
  variant,
}: SharedAskAgentActionProps): React.ReactElement | null {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const identity = useCallerIdentity();
  const isInternal = identity.isKnown && identity.isInternal;
  const { hasCapability } = useCapabilities({ enabled: isInternal });
  const [busy, setBusy] = useState(false);

  if (!isInternal || !hasCapability('colleague_sharing')) {
    return null;
  }

  const label = t('dalton:sharedAskAgent.label');

  const handleClick = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const workspaceId = await resolveChatWorkspace(queryClient, 'all');
      navigate('/chat/t/__default__', {
        state: {
          workspaceId,
          draftMessage: buildSharedAskAgentDraft(kind, code),
          draftAppend: true,
        },
      });
    } catch {
      toast({ variant: 'destructive', title: t('dalton:sharedAskAgent.failed') });
    } finally {
      setBusy(false);
    }
  };

  if (variant === 'topbar') {
    return (
      <ShareTopBarAction
        icon={Bot}
        label={label}
        onClick={() => void handleClick()}
        disabled={busy}
      />
    );
  }

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={() => void handleClick()}
      disabled={busy}
      className="h-9 md:h-7 gap-1.5 px-2.5 text-xs shrink-0"
    >
      <Bot className="h-3.5 w-3.5" />
      <span>{label}</span>
    </Button>
  );
}
