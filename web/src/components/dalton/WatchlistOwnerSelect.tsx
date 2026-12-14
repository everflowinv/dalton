import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Select } from '@/components/ui/select';
import { queryKeys } from '@/lib/queryKeys';
import { formatCompanyMemberLabel } from '@/lib/dalton/companyMembers';
import { listCompanyMembers, type CompanyMemberOption } from '@/pages/Monitors/api';
import { DaltonInlineNotice, DaltonLoadingRow } from './primitives';

const EMPTY_MEMBERS: readonly CompanyMemberOption[] = [];

interface WatchlistOwnerSelectProps {
  id: string;
  value: string;
  onChange: (userId: string) => void;
}

export default function WatchlistOwnerSelect({ id, value, onChange }: WatchlistOwnerSelectProps) {
  const { t } = useTranslation();
  const membersQuery = useQuery<CompanyMemberOption[]>({
    queryKey: queryKeys.daltonMonitors.companyMembers(),
    queryFn: listCompanyMembers,
    staleTime: 60_000,
  });

  const members = membersQuery.data ?? EMPTY_MEMBERS;
  // Only while there is nothing to choose from yet; cached members stay usable during any refresh.
  const loading = membersQuery.data === undefined && membersQuery.isFetching;
  const trimmedValue = value.trim();
  const hasSelectedMember = !trimmedValue || members.some((m) => m.user_id === trimmedValue);

  return (
    <>
      <div className="max-w-sm space-y-1.5">
        <Select
          id={id}
          aria-label={t('automation:watchlistOwnerLabel')}
          value={trimmedValue}
          disabled={loading}
          onChange={(e) => onChange(e.target.value)}
        >
          <option value="">{t('automation:watchlistOwnerUnassigned')}</option>
          {trimmedValue && !hasSelectedMember && (
            <option value={trimmedValue}>
              {t('automation:watchlistOwnerCurrentBound', { id: trimmedValue })}
            </option>
          )}
          {members.map((member) => (
            <option key={member.user_id} value={member.user_id}>
              {formatCompanyMemberLabel(member)}
            </option>
          ))}
        </Select>
        {loading ? (
          <DaltonLoadingRow label={t('automation:watchlistOwnerLoading')} />
        ) : membersQuery.isError ? (
          <DaltonInlineNotice
            tone="warning"
            action={
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="tap-target h-9 md:h-7 px-2.5 text-xs"
                onClick={() => void membersQuery.refetch()}
              >
                {t('common.retry')}
              </Button>
            }
          >
            {t('automation:watchlistOwnerLoadFailed')}
          </DaltonInlineNotice>
        ) : null}
      </div>
      <p className="automation-form-readout">
        {t('automation:watchlistOwnerHint')}
      </p>
    </>
  );
}
