import type { ElementType } from 'react';
import { useTranslation } from 'react-i18next';
import { KnowledgePublishRow } from '@/components/knowledge/KnowledgePublishRow';

/** The share panel for a conversation someone started in a colleague's workspace: publishing it to the knowledge base, and nothing else. */
export function KnowledgeOnlySharePanel({
  Heading,
  threadId,
  workspaceId,
  shown,
}: {
  Heading: ElementType;
  threadId: string;
  workspaceId: string | null;
  shown: boolean;
}) {
  const { t } = useTranslation();
  return (
    <div className="p-4 *:border-t-0 *:pt-0 *:mt-0">
      <Heading className="sr-only">{t('filePanel:share.shareConversation')}</Heading>
      {shown && <KnowledgePublishRow target={{ kind: 'thread', threadId }} workspaceId={workspaceId} />}
    </div>
  );
}
