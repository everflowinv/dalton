import type { MessageRecord } from '../../hooks/utils/types';
// DALTON-HOOK(deliverable-text): delegate per-segment images_by_message pinning to Dalton helper
import { pinCapturedImagesBySegment } from '@/lib/dalton/capturedImagesBySegment';

/**
 * The bubbles of the turn `bubbleId` writes to, each passed through `stamp`.
 * A turn a reconnect or a steer split across bubbles shares one run, so every
 * assistant bubble under its count takes what the run's `run_end` says.
 */
function stampTurn(messages: MessageRecord[], bubbleId: string, stamp: (m: MessageRecord) => MessageRecord): MessageRecord[] {
  const bubble = messages.find((m) => m.id === bubbleId);
  if (!bubble) return messages;
  const turn = bubble.turnIndex;
  let changed = false;
  const next = messages.map((m) => {
    if (m.role !== 'assistant') return m;
    if (m.id !== bubbleId && (turn === undefined || m.turnIndex !== turn)) return m;
    const stamped = stamp(m);
    if (stamped !== m) changed = true;
    return stamped;
  });
  return changed ? next : messages;
}

/** The turn's bubbles, holding where each image path they streamed was captured. */
export function pinCapturedImages(
  messages: MessageRecord[],
  bubbleId: string,
  images: Readonly<Record<string, string>>,
  imagesByMessage?: Readonly<Record<string, Readonly<Record<string, string>>>>,
): MessageRecord[] {
  // DALTON-HOOK(deliverable-text): use images_by_message per segment with global fallback
  return pinCapturedImagesBySegment(messages, bubbleId, images, imagesByMessage);
}

/** The turn's bubbles, holding the server's verdict on whether the chat draws
 *  the turn, as a replay of it holds the one its `user_message` carries. */
export function stampPostedNothing(messages: MessageRecord[], bubbleId: string, postedNothing: boolean): MessageRecord[] {
  return stampTurn(messages, bubbleId, (m) => (m.postedNothing === postedNothing ? m : { ...m, postedNothing }));
}
