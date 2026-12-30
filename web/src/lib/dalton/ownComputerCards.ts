import type { useTranslation } from 'react-i18next';
import type { RadioCardOption } from '@/pages/ChatAgent/components/radioCardGroup';
import { isDaltonBuild } from '@/config/brand';

/**
 * Whether a browser offers one card for any computer of the user's own. The
 * SSH card opens on the command for the system in front of them, so a card of
 * its own for this PC would give the same command twice, and one for this Mac
 * would send them to a desktop app that cannot add it here.
 */
export function oneCardForOwnComputers(): boolean {
  return isDaltonBuild;
}

/** The two cards in a member's words. `besideThisComputer` is the desktop app's card for the computer it runs on. */
export function memberCard(
  t: ReturnType<typeof useTranslation>['t'],
  option: RadioCardOption<string>,
  { besideThisComputer, takesWindows }: { besideThisComputer: boolean; takesWindows: boolean },
): RadioCardOption<string> {
  if (!isDaltonBuild) return option;
  const words = option.value === 'docker'
    ? { title: t('dalton:ownComputer.cloudCard'), description: t('dalton:ownComputer.cloudCardDesc') }
    : option.value === 'ssh'
      ? {
          title: besideThisComputer ? t('dalton:ownComputer.otherCard') : t('dalton:ownComputer.ownCard'),
          // Where Windows cannot be added, the card keeps upstream's description, which leaves it out.
          description: takesWindows ? t('dalton:ownComputer.ownCardDesc') : option.description,
        }
      : null;
  if (!words) return option;
  // A held card's description is the reason it is held.
  return { ...option, title: words.title, description: option.disabled ? option.description : words.description };
}
