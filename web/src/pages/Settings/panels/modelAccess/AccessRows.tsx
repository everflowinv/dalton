import type { ReactNode } from 'react'; // DALTON-HOOK(personal-credentials)
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import type { ConfiguredProvider } from '@/hooks/useConfiguredProviders';
import type { KeyPlace } from '@/hooks/useProviderCatalog';
import { useAvailableModels } from '@/hooks/useProviderModels';
import { AccessRow } from '@/components/modelAccess/AccessRow';
import { isKnownEndpoint, useKnownHosts } from '@/components/modelAccess/endpointTrust';
import { regionTag } from '@/components/modelAccess/optionLabels';
import type { RowStatus } from '@/components/modelAccess/parts';
import type { PlanUse } from '@/components/modelAccess/PlanUsage'; // DALTON-HOOK(plan-usage)
import { usePlanClock } from '@/hooks/useClaudeCodePlan'; // DALTON-HOOK(plan-usage)
import { limitDetail } from '@/lib/claudeCodePlan'; // DALTON-HOOK(plan-usage)
import { keyDetail } from './keyDetail';

/** A key row's status: Connected, unless its own model list says the key was refused. */
export function KeyRow({ p, place, onManage, notAllowed = false, badge, use }: { // DALTON-HOOK(personal-credentials) // DALTON-HOOK(plan-usage)
  p: ConfiguredProvider;
  place?: KeyPlace;
  onManage: () => void;
  /** A rule keeps the user's own keys off: saved, unused, and removable. */
  notAllowed?: boolean;
  badge?: ReactNode; // DALTON-HOOK(personal-credentials)
  use?: PlanUse | null; // DALTON-HOOK(plan-usage)
}) {
  const { t } = useTranslation();
  const clock = usePlanClock(); // DALTON-HOOK(plan-usage)
  const listable = !p.is_custom && p.access_type !== 'local';
  const list = useAvailableModels(listable && !notAllowed ? p.provider : null);
  const knownHosts = useKnownHosts();
  const status: RowStatus = notAllowed ? 'not_allowed' : list.isLoading
    ? 'working'
    : list.data?.status === 'fallback' && list.data.reason === 'unauthorized'
      ? 'refused'
      : use?.limit ? 'limit_reached' : 'connected'; // DALTON-HOOK(plan-usage)
  return (
    <AccessRow
      provider={place?.group.markProvider ?? p.provider}
      name={place?.group.name ?? p.display_name}
      badge={badge} // DALTON-HOOK(personal-credentials)
      tag={regionTag(t, place)}
      unverified={p.access_type !== 'local' && !!p.base_url && isKnownEndpoint(p.base_url, knownHosts) === false}
      detail={use?.limit ? limitDetail(t, use.limit, clock) : keyDetail(p, t)} // DALTON-HOOK(plan-usage)
      use={use} // DALTON-HOOK(plan-usage)
      status={status}
      action={<Button type="button" variant="ghost" size="sm" onClick={onManage}>{t('models:modelAccess.manage')}</Button>}
    />
  );
}
