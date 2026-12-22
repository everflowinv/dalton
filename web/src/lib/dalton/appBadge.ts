import i18n from '@/i18n';
import { getEffectiveObservation, type ThreadAttention } from '@/lib/threadLifecycle/store';
import { buildAttention } from '@/lib/desktopNotifications/notifications';
import { isAutomationRun } from './automationRuns';

/**
 * What the desktop shell badges and lists: unread results but a scheduled
 * task's, which is delivered in its own channel, and every thread waiting for
 * input. `markAllRead` is the label of the shell's menu item, sent while
 * anything is unread, a scheduled task's result included.
 */
export function daltonAttention(sets: ThreadAttention, titleOf: (threadId: string) => string) {
  const unseen = new Set([...sets.unseen].filter((id) => !isAutomationRun(getEffectiveObservation(id)?.runId)));
  return { ...buildAttention({ ...sets, unseen }, titleOf), ...(sets.unseen.size > 0 && { markAllRead: i18n.t('settings:menubar.agent.markAllRead') }) };
}
