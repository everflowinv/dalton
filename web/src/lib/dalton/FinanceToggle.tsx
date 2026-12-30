import { useId } from 'react';
import { useTranslation } from 'react-i18next';
import { HeaderButton } from '@/components/mcp/McpPrimitives';
import { InfoHint } from '@/components/ui/info-hint';
import type { SettingItem } from '@/pages/ChatAgent/components/workspaceSettings/SettingList';

/**
 * One button for the finance rows of a tab of Workspace settings: off while any
 * is on, on once none is. The general rows, and those the user or the team
 * added, stay as they are.
 */
export function FinanceToggle({
  items,
  asked,
  onSet,
}: {
  items: SettingItem[];
  /** What a switch still being saved was asked to be. */
  asked: ReadonlyMap<string, boolean>;
  onSet: (items: SettingItem[], enabled: boolean) => Promise<void>;
}) {
  const { t } = useTranslation();
  const hintId = useId();
  const finance = items.filter((item) => item.finance && !item.locked);
  if (finance.length === 0) return null;
  const on = finance.filter((item) => asked.get(item.key) ?? item.enabled);
  const enable = on.length === 0;
  const label = enable ? t('dalton:workspaceSettings.financeOn') : t('dalton:workspaceSettings.financeOff');
  return (
    <div className="flex items-center justify-end gap-2">
      <InfoHint name={label} id={hintId}>{t('dalton:workspaceSettings.financeHint')}</InfoHint>
      <HeaderButton
        className="tap-target"
        aria-describedby={hintId}
        disabled={finance.some((item) => asked.has(item.key))}
        onClick={() => void onSet(enable ? finance : on, enable)}
      >
        {label}
      </HeaderButton>
    </div>
  );
}
