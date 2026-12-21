import { useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import type { UseCardStateResult } from '../../hooks/useCardState';
import type { SubagentHistorySnapshot } from '../../session/subagents/historyStore';
import { countToolCalls } from '../../session/subagents/subagentMetrics';
import { shouldReadTaskReplay } from '../../session/subagents/subagentStatus';
import { latestRun, type TaskRun } from '../../session/subagents/taskRuns';
import { resolveSubagentDisplayModel } from '../../utils/runModel'; // DALTON-HOOK(subagent-actual-model)
import { cardMatchesTaskRun, readSubagentErrorFrame } from '@/lib/dalton/subagentFailureFrame'; // DALTON-HOOK(subagent-upstream-failure)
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
    const card = cards[`subagent-${id}`]?.subagentData;
    const latest = latestRun(runsOf?.(id) ?? []);
    // DALTON-HOOK(subagent-actual-model): prefer confirmed finalModel (or card drill-in fallback) over admission model
    const model = resolveSubagentDisplayModel(
      latest,
      card?.finalModel as AgentInfo['model'] | undefined,
    );
    return project(id, card, history?.[id], model, latest?.runId); // DALTON-HOOK(subagent-upstream-failure)
  }, [cards, history, runsOf, project]);
}

type CardData = UseCardStateResult['cards'][string]['subagentData'];
type HistoryEntry = SubagentHistorySnapshot['entries'][string];

// DALTON-HOOK(subagent-actual-model): value equality for RunModel so cached AgentInfo stays stable
function sameRunModel(a: AgentInfo['model'], b: AgentInfo['model']): boolean {
  return a?.id === b?.id && a?.provider === b?.provider && a?.effort === b?.effort && a?.displayName === b?.displayName;
}

function createAgentProjector(worker: string) {
  const cache = new WeakMap<object, { source: object; errorAllowed: boolean; agent: AgentInfo }>(); // DALTON-HOOK(subagent-upstream-failure)
  return (id: string, card: CardData, entry: HistoryEntry | undefined, model: AgentInfo['model'], latestRunId?: string) => { // DALTON-HOOK(subagent-upstream-failure)
    // A close and the replay it describes can arrive in either order.
    // Invalidate on a new card or a new source of transcript content.
    const source = entry && shouldReadTaskReplay(card) ? entry : card;
    if (!source) return undefined;
    const errorAllowed = cardMatchesTaskRun(card, { runId: latestRunId }); // DALTON-HOOK(subagent-upstream-failure)
    const key = card ?? source;
    const kept = cache.get(key);
    if (kept?.source === source && kept.errorAllowed === errorAllowed && sameRunModel(kept.agent.model, model)) return kept.agent; // DALTON-HOOK(subagent-upstream-failure)
    const cardError = errorAllowed ? card : undefined; // DALTON-HOOK(subagent-upstream-failure)
    const sourceError = source === card ? cardError : source; // DALTON-HOOK(subagent-upstream-failure)
    const taskId = taskIdFromAgentId(id);
    const messages = (source.messages ?? []) as SubagentMessage[];
    const sameOutcome = !card || card.status === source.status;
    const errorType = cardError?.errorType ?? (sameOutcome ? sourceError?.errorType : undefined); // DALTON-HOOK(subagent-upstream-failure)
    const errorFrame = readSubagentErrorFrame(cardError?.errorFrame ?? (sameOutcome ? sourceError?.errorFrame : undefined)); // DALTON-HOOK(subagent-upstream-failure)
    const agent: AgentInfo = {
      id, model, messages,
      name: card?.displayId || (taskId ? `Task-${taskId}` : worker),
      taskId: source.taskId || card?.agentId || id,
      description: typeof source.description === 'string' ? source.description : '',
      prompt: source.prompt || '',
      type: source.type || 'general-purpose',
      status: card?.status || source.status || 'initializing',
      error: cardError?.error ?? (sameOutcome ? sourceError?.error : undefined), // DALTON-HOOK(subagent-upstream-failure)
      errorType: typeof errorType === 'string' ? errorType : undefined,
      ...(errorFrame ? { errorFrame } : {}), // DALTON-HOOK(subagent-upstream-failure)
      toolCalls: countToolCalls(messages),
      tokenUsage: source.tokenUsage ?? ZERO_USAGE,
      currentTool: card?.currentTool ?? source.currentTool ?? '',
      isActive: !!card && card.isActive !== false,
      ownerTaskId: source.ownerTaskId ?? card?.ownerTaskId,
      workflowRun: card?.workflowRun ?? source.workflowRun,
    };
    cache.set(key, { source, errorAllowed, agent }); // DALTON-HOOK(subagent-upstream-failure)
    return agent;
  };
}
