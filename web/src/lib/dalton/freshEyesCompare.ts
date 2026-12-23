import type { TFunction } from 'i18next';
import { formatQuoteBlock } from '@/components/ui/chat-input.wire';
import { replyText } from '@/pages/ChatAgent/components/messageList/messageText';
import type { ReplyRecord } from '@/pages/ChatAgent/components/messageList/conversationMessage';

/**
 * Concatenate every assistant bubble's prose for `turnIndex` in transcript order,
 * covering steering and disconnect continuations without dropping earlier bubbles.
 */
export function fullTurnReplyText(
  entries: ReadonlyArray<{ message: ReplyRecord & { role?: string }; turnIndex: number | null }>,
  turnIndex: number | null,
): string {
  if (turnIndex === null) return '';
  const parts: string[] = [];
  for (const entry of entries) {
    if (entry.turnIndex !== turnIndex || entry.message.role !== 'assistant') continue;
    const text = replyText(entry.message).trim();
    if (text) parts.push(text);
  }
  return parts.join('\n\n');
}

/**
 * Build the user-visible comparison message carrying both the main reply and
 * the independent answer as untruncated quote blocks (§4.9).
 */
export function buildFreshEyesCompareMessage({
  mainText,
  independentText,
  t,
}: {
  mainText: string;
  independentText: string;
  t: TFunction;
}): string {
  const mainQuote = formatQuoteBlock({
    kind: 'quote',
    snippet: mainText,
    from: { kind: 'message', speaker: t('dalton:freshEyes.mainAnswerQuoteSource') },
  });
  const independentQuote = formatQuoteBlock({
    kind: 'quote',
    snippet: independentText,
    from: { kind: 'message', speaker: t('dalton:freshEyes.quoteSource') },
  });
  return `${mainQuote}\n${independentQuote}\n${t('dalton:freshEyes.comparePrompt')}`;
}
