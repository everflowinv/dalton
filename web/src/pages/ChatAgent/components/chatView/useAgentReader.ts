import { useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import type { UseCardStateResult } from '../../hooks/useCardState';
import type { SubagentHistorySnapshot } from '../../session/subagents/historyStore';
import { countTaskCalls } from '../../session/subagents/deferredRuns';
import { shouldReadTaskReplay } from '../../session/subagents/subagentStatus';
import { latestRun, type TaskRun } from '../../session/subagents/taskRuns';
import { resolveSubagentDisplayModel } from '../../utils/runModel'; // DALTON-HOOK(subagent-actual-model)
import { readSubagentErrorFrame, withCurrentRunError } from '@/lib/dalton/subagentFailureFrame'; // DALTON-HOOK(subagent-upstream-failure)
import { taskIdFromAgentId } from '../../utils/agentId';
import { ZERO_USAGE } from '../../utils/tokenUsage';
import type { AgentInfo, SubagentMessage } from './types';

/** Read only the task being shown. Cards and replay entries are replaced
 * independently, so another task streaming leaves this snapshot intact. */
export function useAgentReader(
  cards: UseCardStateResult['cards'],
  history: SubagentHistorySnapshot['entries'],
  runsOf: (id: string) => readonly TaskRun[],
) {
  const { t } = useTranslation();
  const worker = t('chatView:chat.worker');
  const project = useMemo(() => createAgentProjector(worker), [worker]);
  return useCallback((id: string) => {
    const latest = latestRun(runsOf?.(id) ?? []); // DALTON-HOOK(subagent-upstream-failure)
    const card = withCurrentRunError(cards[`subagent-${id}`]?.subagentData, latest?.runId); // DALTON-HOOK(subagent-upstream-failure)
    // DALTON-HOOK(subagent-actual-model): prefer confirmed finalModel (or card drill-in fallback) over admission model
    const model = resolveSubagentDisplayModel(
      latest, // DALTON-HOOK(subagent-upstream-failure)
      card?.finalModel as AgentInfo['model'] | undefined,
    );
    return project(id, card, history?.[id], latest, model);
  }, [cards, history, runsOf, project]);
}

type CardData = UseCardStateResult['cards'][string]['subagentData'];
type HistoryEntry = SubagentHistorySnapshot['entries'][string];

// DALTON-HOOK(subagent-actual-model): value equality for RunModel so cached AgentInfo stays stable
function sameRunModel(a: AgentInfo['model'], b: AgentInfo['model']): boolean {
  return a?.id === b?.id && a?.provider === b?.provider && a?.effort === b?.effort && a?.displayName === b?.displayName;
}

function createAgentProjector(worker: string) {
  const cache = new WeakMap<object, { source: object; run?: TaskRun; waiting?: HistoryEntry; agent: AgentInfo }>();
  return (id: string, card: CardData, entry: HistoryEntry | undefined, run: TaskRun | undefined, model: AgentInfo['model']) => {
    // A close and the replay it describes can arrive in either order.
    // Invalidate on a new card or a new source of transcript content.
    const source = entry && shouldReadTaskReplay(card, entry) ? entry : card;
    if (!source) return undefined;
    const key = card ?? source;
    const kept = cache.get(key);
    // Its calls count beside a card's, and an older page can add to them.
    const waiting = entry?.deferred ? entry : undefined;
    if (kept?.source === source && kept.run === run && kept.waiting === waiting
      && sameRunModel(kept.agent.model, model)) return kept.agent;
    const taskId = taskIdFromAgentId(id);
    const messages = (source.messages ?? []) as SubagentMessage[];
    const sameOutcome = !card || card.status === source.status;
    const errorType = card?.errorType ?? (sameOutcome ? source.errorType : undefined);
    const errorFrame = readSubagentErrorFrame(card?.errorFrame ?? (sameOutcome ? source.errorFrame : undefined)); // DALTON-HOOK(subagent-upstream-failure)
    const agent: AgentInfo = {
      id, messages, model, deferred: !!waiting,
      name: card?.displayId || (taskId ? `Task-${taskId}` : worker),
      taskId: source.taskId || card?.agentId || id,
      description: typeof source.description === 'string' ? source.description : '',
      prompt: source.prompt || '',
      type: source.type || 'general-purpose',
      status: card?.status || source.status || 'initializing',
      error: card?.error ?? (sameOutcome ? source.error : undefined),
      errorType: typeof errorType === 'string' ? errorType : undefined,
      ...(errorFrame ? { errorFrame } : {}), // DALTON-HOOK(subagent-upstream-failure)
      toolCalls: countTaskCalls(messages, entry, run),
      tokenUsage: source.tokenUsage ?? ZERO_USAGE,
      currentTool: card?.currentTool ?? source.currentTool ?? '',
      isActive: !!card && card.isActive !== false,
      ownerTaskId: source.ownerTaskId ?? card?.ownerTaskId,
      workflowRun: card?.workflowRun ?? source.workflowRun,
    };
    cache.set(key, { source, run, waiting, agent });
    return agent;
  };
}
