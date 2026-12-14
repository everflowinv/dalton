import { lazy, Suspense } from 'react';
import { isPlatformMode } from '@/config/hostMode';
import { canShowDaltonTeamBudgetInPersonal } from '@/lib/dalton/budgetSettings';
import { useDaltonSettingsVisibility } from '../../components/SettingsRail';
import { PlanPanel } from '../PlanPanel';

const DaltonBudgetCard = lazy(() =>
  import('./DaltonBudgetCard').then((m) => ({ default: m.DaltonBudgetCard })),
);
const DaltonTeamBudgetCard = lazy(() =>
  import('./DaltonTeamBudgetCard').then((m) => ({ default: m.DaltonTeamBudgetCard })),
);

/**
 * Usage & Budget section panel: personal daily budget card (+ PlanPanel on hosted builds;
 * + team budget card below in single-user OSS mode where Team Members is hidden).
 */
export function DaltonBudgetPanel() {
  const ctx = useDaltonSettingsVisibility();
  const showTeamBudget = canShowDaltonTeamBudgetInPersonal(ctx);

  return (
    <div className="space-y-8">
      {isPlatformMode && <PlanPanel />}
      <Suspense fallback={null}>
        <DaltonBudgetCard />
        {showTeamBudget && (
          <DaltonTeamBudgetCard ctx={ctx} cardId="dalton-team-budget-oss" />
        )}
      </Suspense>
    </div>
  );
}
