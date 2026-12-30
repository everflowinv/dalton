import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover';
import { MarkAllReadButton } from '@/lib/dalton/MarkAllReadButton'; // DALTON-HOOK(mark-all-read)
import { DisplayOptionsButton } from './DisplayOptionsTrigger';
import {
  setNavPrefs,
  useNavPrefs,
  type BotThreadsOrder,
  type BotThreadsPlace,
  type DisplayLimit,
  type NavOrderBy,
} from '../utils/navPrefs';

const ORDER_CHOICES: readonly NavOrderBy[] = ['activity', 'name', 'custom'];
const LIMIT_CHOICES: readonly DisplayLimit[] = [5, 10, 'all'];
const THREAD_CHOICES: readonly number[] = [5, 10, 20];
const BOT_THREADS_CHOICES: readonly BotThreadsPlace[] = ['bot', 'workspace', 'both'];
const BOT_ORDER_CHOICES: readonly BotThreadsOrder[] = ['activity', 'created'];
const BOT_START_CHOICES = ['open', 'folded'] as const;

export interface ChoiceGroupProps<T extends string | number> {
  label: string;
  choices: readonly T[];
  value: T;
  format: (choice: T) => string;
  onSelect: (choice: T) => void;
}

export function ChoiceGroup<T extends string | number>({
  label,
  choices,
  value,
  format,
  onSelect,
}: ChoiceGroupProps<T>) {
  return (
    <div>
      <div className="text-xs font-medium mb-1.5" style={{ color: 'var(--color-text-secondary)' }}>
        {label}
      </div>
      <div
        className="flex rounded-lg overflow-hidden"
        style={{ border: '1px solid var(--color-border-muted)' }}
      >
        {choices.map((choice) => (
          <button
            type="button"
            key={String(choice)}
            onClick={() => onSelect(choice)}
            aria-pressed={value === choice}
            className="flex-1 flex items-center justify-center px-2 py-1.5 text-xs font-medium transition-colors"
            style={{
              backgroundColor: value === choice ? 'var(--color-graphite-soft)' : 'transparent',
              color: value === choice ? 'var(--color-graphite)' : 'var(--color-text-tertiary)',
            }}
          >
            {format(choice)}
          </button>
        ))}
      </div>
    </div>
  );
}

interface DisplayOptionsPopoverProps {
  children: ReactNode;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  triggerTestId?: string;
  contentTestId?: string;
  ariaLabel?: string;
}

/**
 * Shared trigger button + popover shell for sidebar section display options.
 */
export function DisplayOptionsPopover({
  children,
  open,
  onOpenChange,
  triggerTestId,
  contentTestId,
  ariaLabel,
}: DisplayOptionsPopoverProps) {
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <DisplayOptionsButton triggerTestId={triggerTestId} ariaLabel={ariaLabel} />
      </PopoverTrigger>
      <PopoverContent align="start" sideOffset={6} className="w-56 p-3 space-y-3" data-testid={contentTestId}>
        {children}
      </PopoverContent>
    </Popover>
  );
}

interface ControlledPopoverProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/**
 * Lazy-loaded popover body for the workspace navigation panel display options.
 */
export function NavDisplayOptionsPopover({ open, onOpenChange }: ControlledPopoverProps) {
  const { t } = useTranslation();
  const { workspaceLimit, threadPageSize, orderBy } = useNavPrefs();

  return (
    <DisplayOptionsPopover open={open} onOpenChange={onOpenChange}>
      <ChoiceGroup
        label={t('nav.orderBy')}
        choices={ORDER_CHOICES}
        value={orderBy}
        format={(c) => (c === 'activity' ? t('workspaces:workspace.activity') : c === 'name' ? t('common.name') : t('workspaces:workspace.custom'))}
        onSelect={(c) => setNavPrefs({ orderBy: c })}
      />
      <ChoiceGroup
        label={t('nav.workspacesShown')}
        choices={LIMIT_CHOICES}
        value={workspaceLimit}
        format={(c) => (c === 'all' ? t('nav.all') : String(c))}
        onSelect={(c) => setNavPrefs({ workspaceLimit: c })}
      />
      <ChoiceGroup
        label={t('nav.threadsPerWorkspace')}
        choices={THREAD_CHOICES}
        value={threadPageSize}
        format={(c) => String(c)}
        onSelect={(c) => setNavPrefs({ threadPageSize: c })}
      />
      {/* DALTON-HOOK(mark-all-read) */}
      <MarkAllReadButton label={t('workspaces:workspace.markAllRead')} />
    </DisplayOptionsPopover>
  );
}

/**
 * Lazy-loaded popover body for the Bots section display options: where handed-off
 * threads are listed and, under their bots, in what order and whether they start open.
 */
export function BotDisplayOptionsPopover({ open, onOpenChange }: ControlledPopoverProps) {
  const { t } = useTranslation();
  const { botThreadsIn, botThreadsOrder, botThreadsOpen } = useNavPrefs();

  return (
    <DisplayOptionsPopover open={open} onOpenChange={onOpenChange} ariaLabel={t('nav.bots.displayOptions')}>
      <ChoiceGroup
        label={t('nav.bots.threadsIn')}
        choices={BOT_THREADS_CHOICES}
        value={botThreadsIn}
        format={(c) => (c === 'bot' ? t('nav.bots.underBot') : c === 'workspace' ? t('nav.bots.inWorkspace') : t('nav.bots.inBoth'))}
        onSelect={(c) => setNavPrefs({ botThreadsIn: c })}
      />
      {/* Both are of the lists under the bots, which "Workspace" has none of. */}
      {botThreadsIn !== 'workspace' && (
        <>
          <ChoiceGroup
            label={t('nav.bots.threadsOrder')}
            choices={BOT_ORDER_CHOICES}
            value={botThreadsOrder}
            format={(c) => (c === 'created' ? t('nav.bots.orderCreated') : t('workspaces:workspace.activity'))}
            onSelect={(c) => setNavPrefs({ botThreadsOrder: c })}
          />
          <ChoiceGroup
            label={t('nav.bots.threadsStart')}
            choices={BOT_START_CHOICES}
            value={botThreadsOpen ? 'open' : 'folded'}
            format={(c) => (c === 'open' ? t('nav.bots.startOpen') : t('nav.bots.startFolded'))}
            onSelect={(c) => setNavPrefs({ botThreadsOpen: c === 'open' })}
          />
        </>
      )}
    </DisplayOptionsPopover>
  );
}

interface SectionDisplayOptionsPopoverProps extends ControlledPopoverProps {
  triggerTestId?: string;
  contentTestId?: string;
  ariaLabel?: string;
  orderBy: NavOrderBy;
  limit: DisplayLimit;
  onOrderChange: (orderBy: NavOrderBy) => void;
  onLimitChange: (limit: DisplayLimit) => void;
}

/**
 * Lazy-loaded popover body for sidebar sections with order + item-limit controls.
 */
export function SectionDisplayOptionsPopover({
  open,
  onOpenChange,
  triggerTestId,
  contentTestId,
  ariaLabel,
  orderBy,
  limit,
  onOrderChange,
  onLimitChange,
}: SectionDisplayOptionsPopoverProps) {
  const { t } = useTranslation();
  const formatOrderChoice = (c: NavOrderBy) =>
    c === 'activity' ? t('workspaces:workspace.activity') : c === 'name' ? t('common.name') : t('workspaces:workspace.custom');

  return (
    <DisplayOptionsPopover
      open={open}
      onOpenChange={onOpenChange}
      triggerTestId={triggerTestId}
      contentTestId={contentTestId}
      ariaLabel={ariaLabel}
    >
      <ChoiceGroup
        label={t('nav.orderBy')}
        choices={ORDER_CHOICES}
        value={orderBy}
        format={formatOrderChoice}
        onSelect={onOrderChange}
      />
      <ChoiceGroup
        label={t('nav.itemsShown')}
        choices={LIMIT_CHOICES}
        value={limit}
        format={(c) => (c === 'all' ? t('nav.all') : String(c))}
        onSelect={onLimitChange}
      />
    </DisplayOptionsPopover>
  );
}
