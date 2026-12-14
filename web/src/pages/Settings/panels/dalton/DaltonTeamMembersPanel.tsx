import { lazy, Suspense } from 'react';
import { canShowDaltonTeamBudgetInMembers } from '@/lib/dalton/budgetSettings';
import { useDaltonSettingsVisibility } from '../../components/SettingsRail';
import { DaltonInvitesCard, isDaltonInvitesSettingVisible } from './DaltonInvitesCard';
import { DaltonMembersCard, isDaltonMembersSettingVisible } from './DaltonMembersCard';
import { FeishuReadScopesCard, isDaltonFeishuScopesSettingVisible } from './FeishuReadScopesCard';

const DaltonTeamBudgetCard = lazy(() =>
  import('./DaltonTeamBudgetCard').then((m) => ({ default: m.DaltonTeamBudgetCard })),
);

/** Team Management -> Members & Access panel (members, team budget and Feishu scopes for admin; invites for internal+). */
export function DaltonTeamMembersPanel() {
  const ctx = useDaltonSettingsVisibility();

  return (
    <div className="space-y-8">
      {isDaltonMembersSettingVisible(ctx) && <DaltonMembersCard ctx={ctx} />}
      {isDaltonInvitesSettingVisible(ctx) && <DaltonInvitesCard ctx={ctx} />}
      {canShowDaltonTeamBudgetInMembers(ctx) && (
        <Suspense fallback={null}>
          <DaltonTeamBudgetCard ctx={ctx} />
        </Suspense>
      )}
      {isDaltonFeishuScopesSettingVisible(ctx) && <FeishuReadScopesCard ctx={ctx} />}
    </div>
  );
}
