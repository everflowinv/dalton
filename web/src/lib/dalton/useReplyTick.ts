import { useState } from 'react';

/**
 * "For the agent" on a reply. It follows the surface's default until ticked or
 * written under, so a default that moves meanwhile leaves words in hand as they
 * were; once sent, the next reply follows it again. With no surface default it
 * starts ticked and keeps what the person last chose, as upstream has it.
 */
export function useReplyTick(defaultForAgent: boolean | undefined) {
  const [own, setOwn] = useState<boolean | null>(null);
  const tick = own ?? defaultForAgent ?? true;
  return {
    tick,
    setTick: setOwn,
    onWords: (words: string) => { if (own === null && words.trim()) setOwn(tick); },
    onSent: () => { if (defaultForAgent !== undefined) setOwn(null); },
  };
}
