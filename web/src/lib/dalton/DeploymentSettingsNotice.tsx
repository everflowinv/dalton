import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { DaltonInlineNotice } from '@/components/dalton/primitives';

export interface DeploymentStaleDraftNoticeProps {
  groupKey: string;
  baseRevision: number | undefined;
  currentRevision: number;
  onDiscard: () => void;
  onRebase: () => void;
}

/**
 * Shared warning banner shown when a deployment settings draft started on an older revision
 * than the latest server snapshot. Lets the admin discard the stale draft or rebase it.
 */
export function DeploymentStaleDraftNotice({
  groupKey,
  baseRevision,
  currentRevision,
  onDiscard,
  onRebase,
}: DeploymentStaleDraftNoticeProps) {
  const { t } = useTranslation();
  if (baseRevision === undefined || baseRevision === currentRevision) {
    return null;
  }
  return (
    <DaltonInlineNotice tone="warning" testId={`${groupKey}-stale-draft-notice`}>
      <div className="space-y-2">
        <div>
          {t('settings:dalton.deploymentCredentials.staleDraftNotice', {
            current: currentRevision,
            base: baseRevision,
          })}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="tap-target h-7 text-xs"
            data-testid={`${groupKey}-discard-draft-btn`}
            onClick={onDiscard}
          >
            {t('settings:dalton.deploymentCredentials.discardDraft')}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="tap-target h-7 text-xs"
            data-testid={`${groupKey}-rebase-draft-btn`}
            onClick={onRebase}
          >
            {t('settings:dalton.deploymentCredentials.confirmDraftRebase', {
              revision: currentRevision,
            })}
          </Button>
        </div>
      </div>
    </DaltonInlineNotice>
  );
}
