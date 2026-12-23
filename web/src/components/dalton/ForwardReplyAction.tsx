import React, { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Send } from 'lucide-react';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { InPlaceSwap } from '@/components/ui/inPlaceSwap';
import { Loader } from '@/components/ui/loader';
import { toast } from '@/components/ui/use-toast';
import { useCapabilities } from '@/hooks/useCapabilities';
import { queryKeys } from '@/lib/queryKeys';
import { randomUUID } from '@/lib/randomUUID';
import { forwardReply, type ForwardReplyPlatform } from '@/lib/dalton/forwardReplyApi';
import { isWeixinAccountUsable } from '@/lib/dalton/weixinUsable';
import { fetchDaltonChannelBindings } from '@/pages/Settings/utils/daltonApi';

const SENT_MS = 1500;
const BINDINGS_STALE_MS = 5 * 60_000;

interface ForwardReplyOption {
  platform: ForwardReplyPlatform;
  label: string;
  channelName: string;
  disabled: boolean;
  disabledHint?: string;
}

export interface ForwardReplyActionProps {
  threadId: string;
  /** When set, forwards that completed independent answer instead of the main turn reply. */
  freshEyesId?: string;
  /** Explicit parent response ID when forwarding an independent answer. */
  responseId: string;
  buttonClassName: string;
  iconClassName: string;
  iconStyle: React.CSSProperties;
  doneIcon: React.ReactNode;
}

function errorKeyForCode(code: string | null): string {
  switch (code) {
    case 'reply_replaced':
      return 'dalton:forwardReply.errors.reply_replaced';
    case 'nothing_to_forward':
      return 'dalton:forwardReply.errors.nothing_to_forward';
    case 'agent_messages_off':
      return 'dalton:forwardReply.errors.agent_messages_off';
    case 'dm_not_allowed':
      return 'dalton:forwardReply.errors.dm_not_allowed';
    case 'weixin_context_token_stale':
      return 'dalton:forwardReply.errors.weixin_context_token_stale';
    case 'not_linked':
      return 'dalton:forwardReply.errors.not_linked';
    case 'colleague_outbound_blocked':
    case 'personal_integration_outbound_blocked':
      return 'dalton:forwardReply.errors.outbound_blocked';
    default:
      return 'dalton:forwardReply.errors.generic';
  }
}

export function ForwardReplyAction({
  threadId,
  freshEyesId,
  responseId,
  buttonClassName,
  iconClassName,
  iconStyle,
  doneIcon,
}: ForwardReplyActionProps): React.ReactElement | null {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { hasCapability } = useCapabilities();
  const canFeishu = hasCapability('channel_feishu');
  const canDiscord = hasCapability('channel_discord');
  const canWeixin = hasCapability('channel_weixin');
  const canAny = canFeishu || canDiscord || canWeixin;

  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState(false);
  const sentTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (sentTimerRef.current) clearTimeout(sentTimerRef.current);
  }, []);

  const bindingsQuery = useQuery({
    queryKey: queryKeys.dalton.channelBindings(),
    queryFn: () =>
      typeof fetchDaltonChannelBindings === 'function'
        ? fetchDaltonChannelBindings()
        : Promise.resolve(null),
    enabled: canAny,
    staleTime: BINDINGS_STALE_MS,
    retry: false,
  });

  if (!canAny) return null;

  const data = bindingsQuery.data;
  const options: ForwardReplyOption[] = [];

  if (canFeishu && data?.bindings?.feishu?.linked) {
    options.push({
      platform: 'feishu',
      label: t('dalton:forwardReply.platforms.feishu'),
      channelName: t('dalton:forwardReply.channels.feishu'),
      disabled: false,
    });
  }

  if (canWeixin && isWeixinAccountUsable(data?.weixin_account)) {
    const needsMessage = data?.bindings?.weixin?.has_usable_context_token === false;
    options.push({
      platform: 'weixin',
      label: t('dalton:forwardReply.platforms.weixin'),
      channelName: t('dalton:forwardReply.channels.weixin'),
      disabled: needsMessage,
      disabledHint: needsMessage ? t('dalton:forwardReply.weixinNeedsMessage') : undefined,
    });
  }

  if (canDiscord && data?.bindings?.discord?.linked) {
    options.push({
      platform: 'discord',
      label: t('dalton:forwardReply.platforms.discord'),
      channelName: t('dalton:forwardReply.channels.discord'),
      disabled: false,
    });
  }

  if (options.length === 0) return null;

  const triggerLabel = t('dalton:forwardReply.trigger');

  const handleSelect = async (option: ForwardReplyOption) => {
    if (sending || option.disabled) return;
    setSending(true);
    try {
      const result = await forwardReply({
        thread_id: threadId,
        response_id: responseId,
        platform: option.platform,
        request_id: randomUUID(),
        ...(freshEyesId ? { fresh_eyes_id: freshEyesId } : {}),
      });
      if (result.status === 'sent') {
        setSent(true);
        if (sentTimerRef.current) clearTimeout(sentTimerRef.current);
        sentTimerRef.current = setTimeout(() => setSent(false), SENT_MS);
        toast({ title: t('dalton:forwardReply.sent', { platform: option.label }) });
      } else if (result.status === 'partial') {
        toast({ title: t('dalton:forwardReply.partial') });
      } else if (result.status === 'unknown') {
        toast({ title: t('dalton:forwardReply.unknown', { channel: option.channelName }) });
      } else {
        if (result.code === 'weixin_context_token_stale' || result.code === 'not_linked') {
          void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.channelBindings() });
        }
        toast({ variant: 'destructive', title: t(errorKeyForCode(result.code)) });
      }
    } catch {
      toast({ variant: 'destructive', title: t('dalton:forwardReply.errors.generic') });
    }
    setSending(false);
  };

  return (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          disabled={sending}
          aria-busy={sending || undefined}
          className={buttonClassName}
          title={triggerLabel}
          aria-label={triggerLabel}
        >
          {sending ? (
            <Loader size={12} style={iconStyle} />
          ) : (
            <InPlaceSwap
              swapped={sent}
              scale
              from={<Send className={iconClassName} style={iconStyle} />}
              to={doneIcon}
            />
          )}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        // Keep a tap on the portalled menu from toggling the bubble's touch reveal;
        // pointerdown must still reach Radix's document listener for outside-click close.
        onClick={(e) => e.stopPropagation()}
      >
        {options.map((option) => (
          <DropdownMenuItem
            key={option.platform}
            disabled={option.disabled}
            className={option.disabledHint ? 'flex-col items-start gap-0.5' : undefined}
            onSelect={() => {
              void handleSelect(option);
            }}
          >
            <span>{option.label}</span>
            {option.disabledHint && (
              <span className="text-xs text-(--color-text-tertiary)">{option.disabledHint}</span>
            )}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export default ForwardReplyAction;
