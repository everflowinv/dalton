import type { TFunction } from 'i18next';
import type { TextAnchor } from '@/pages/ChatAgent/components/selectionQuote/quoteAnchor';

export const FRESH_EYES_CONTAINER_ATTR = 'data-fresh-eyes-id';

const elementOf = (node: Node): Element | null =>
  node.nodeType === Node.TEXT_NODE ? node.parentElement : (node as Element);

/**
 * Return the localized quote source label when a selection or hovered block
 * falls wholly inside an independent answer card.
 */
export function freshEyesSpeaker(anchor: TextAnchor, t: TFunction): string | null {
  if (anchor.kind === 'rect') return null;
  const startCard = elementOf(anchor.range.startContainer)?.closest?.(`[${FRESH_EYES_CONTAINER_ATTR}]`);
  const endCard = elementOf(anchor.range.endContainer)?.closest?.(`[${FRESH_EYES_CONTAINER_ATTR}]`);
  if (!startCard || startCard !== endCard) return null;
  return t('dalton:freshEyes.quoteSource');
}
