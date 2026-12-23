import { lazy, Suspense } from 'react';
import { useCanPublishKnowledge } from '@/hooks/useKnowledge';
import { withCopy } from '@/i18n';
import type { KnowledgeTarget } from '@/types/knowledge';

const Row = lazy(withCopy(() => import('./KnowledgeShareRow'), ['drive', 'knowledge', 'mcp']));

/**
 * A conversation's way into a knowledge base in its share panel, shown only
 * to someone who may publish to one; its code and copy load once it shows.
 */
// DALTON-HOOK(company-knowledge): forward personalPrivate flag to disable publishing with reason
export function KnowledgePublishRow({
  target,
  workspaceId = null,
  personalPrivate = false,
}: {
  target: KnowledgeTarget;
  workspaceId?: string | null;
  personalPrivate?: boolean;
}) {
  const can = useCanPublishKnowledge();
  if (!can) return null;
  return (
    <Suspense fallback={null}>
      <Row target={target} workspaceId={workspaceId} personalPrivate={personalPrivate} />
    </Suspense>
  );
}
