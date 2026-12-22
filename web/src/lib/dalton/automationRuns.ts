/**
 * The scheduled tasks' runs the feed has named (`origin` on a `run_started`
 * event and on a snapshot entry). Their results keep the unread dot in the
 * thread list and stay out of the app badge.
 */
import { createEmitter } from '@/lib/emitter';

const automationRuns = new Set<string>();
const named = createEmitter();

/** Called when a run is first named: a snapshot can name one whose result is already counted. */
export const subscribeAutomationRuns = named.subscribe;

export function noteRunOrigin(entry: { run_id?: string | null; origin?: string | null }): void {
  if (entry.origin !== 'automation' || !entry.run_id || automationRuns.has(entry.run_id)) return;
  automationRuns.add(entry.run_id);
  named.emit();
}

export function isAutomationRun(runId: string | undefined): boolean {
  return runId !== undefined && automationRuns.has(runId);
}
