import { Children, cloneElement, isValidElement, type ReactNode } from 'react';
import { Disclosure } from '@/components/ui/Disclosure';
import { cn } from '@/lib/utils';
import { SettingRow } from '@/pages/Settings/components/SettingsLayout';

const ITEM_DETAIL_DIVIDER_CLASS = 'px-[18px] pb-3.5 pt-2.5 border-t border-[var(--color-border-muted)]';
const ITEM_DETAIL_CONTINUATION_CLASS = 'px-[18px] pb-3.5';

function renderItemDetails(children: ReactNode): ReactNode {
  const nodes = Children.toArray(children).filter((node) => node !== '');
  if (nodes.length === 0) return null;

  const blocks: ReactNode[] = [];
  let plainGroup: ReactNode[] = [];
  let plainGroupIndex = 0;
  let disclosureIndex = 0;
  let hasVisibleDivider = false;

  const flushPlain = () => {
    if (plainGroup.length === 0) return;
    const className = hasVisibleDivider ? ITEM_DETAIL_CONTINUATION_CLASS : ITEM_DETAIL_DIVIDER_CLASS;
    hasVisibleDivider = true;
    blocks.push(
      <div key={`detail-${plainGroupIndex}`} className={className}>
        {plainGroup}
      </div>,
    );
    plainGroupIndex += 1;
    plainGroup = [];
  };

  for (const node of nodes) {
    if (isValidElement<{ className?: string; open?: boolean }>(node) && node.type === Disclosure) {
      flushPlain();
      const className = hasVisibleDivider ? ITEM_DETAIL_CONTINUATION_CLASS : ITEM_DETAIL_DIVIDER_CLASS;
      if (node.props.open) {
        hasVisibleDivider = true;
      }
      blocks.push(
        cloneElement(node, {
          key: node.key ?? `disclosure-${disclosureIndex}`,
          className: cn(className, node.props.className),
        }),
      );
      disclosureIndex += 1;
    } else {
      plainGroup.push(node);
    }
  }
  flushPlain();

  return blocks;
}

export interface DaltonKeyValueListProps {
  children: ReactNode;
  className?: string;
  empty?: ReactNode;
  isEmpty?: boolean;
}

/** Bordered list container using upstream .settings-card hairline dividers. */
export function DaltonKeyValueList({
  children,
  className,
  empty,
  isEmpty = false,
}: DaltonKeyValueListProps) {
  if (isEmpty && empty) {
    return (
      <div
        className={cn('settings-card px-3.5 py-3 text-xs', className)}
        style={{ color: 'var(--color-text-tertiary)' }}
      >
        {empty}
      </div>
    );
  }
  return (
    <div className={cn('settings-card', className)}>
      {children}
    </div>
  );
}

export interface DaltonItemRowProps {
  leading?: ReactNode;
  title: ReactNode;
  subtitle?: ReactNode;
  meta?: ReactNode;
  trailing?: ReactNode;
  children?: ReactNode;
  className?: string;
  testId?: string;
}

/** Standard list item row built on upstream SettingRow, with optional expanded detail body. */
export function DaltonItemRow({
  leading,
  title,
  subtitle,
  meta,
  trailing,
  children,
  className,
  testId,
}: DaltonItemRowProps) {
  const composedLabel = leading ? (
    <span className="inline-flex flex-wrap items-center gap-2">
      <span className="shrink-0">{leading}</span>
      <span className="inline-flex flex-wrap items-center gap-2">{title}</span>
    </span>
  ) : (
    <span className="inline-flex flex-wrap items-center gap-2">{title}</span>
  );

  const composedDesc =
    subtitle || meta ? (
      <span className="block space-y-0.5">
        {subtitle && <span className="block break-words">{subtitle}</span>}
        {meta && (
          <span
            className="block text-[11px] leading-4"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {meta}
          </span>
        )}
      </span>
    ) : undefined;

  return (
    <div data-testid={testId} className={className}>
      <SettingRow label={composedLabel} description={composedDesc}>
        {trailing ? (
          <div className="flex items-center gap-1.5 md:shrink-0 max-md:flex-wrap max-md:min-w-0 max-md:max-w-full">
            {trailing}
          </div>
        ) : undefined}
      </SettingRow>
      {renderItemDetails(children)}
    </div>
  );
}

export interface DaltonKeyValueItem {
  label: ReactNode;
  value: ReactNode;
  hint?: ReactNode;
  testId?: string;
}

export interface DaltonKeyValueGridProps {
  items: DaltonKeyValueItem[];
  columns?: 2 | 3 | 4;
  className?: string;
}

/** Structured read-only metric / fact grid matching upstream .settings-card + Quiet Workspace typography. */
export function DaltonKeyValueGrid({
  items,
  columns = 3,
  className,
}: DaltonKeyValueGridProps) {
  const gridCols =
    columns === 2
      ? 'grid-cols-1 sm:grid-cols-2'
      : columns === 4
        ? 'grid-cols-1 sm:grid-cols-4'
        : 'grid-cols-1 sm:grid-cols-3';

  return (
    <div className={cn('settings-card grid gap-3 px-4 py-3', gridCols, className)}>
      {items.map((item, idx) => (
        // The settings-card divider rule (`.settings-card > * + *`) is for stacked rows; grid
        // cells sit side by side, so it would draw a stray line above every cell after the first.
        <div
          key={idx}
          data-testid={item.testId}
          className="min-w-0 space-y-0.5"
          style={{ borderTop: 'none' }}
        >
          <div
            className="text-[11px] font-medium uppercase tracking-wider"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {item.label}
          </div>
          <div
            className="text-sm font-medium tabular-nums truncate"
            style={{ color: 'var(--color-text-primary)' }}
          >
            {item.value}
          </div>
          {item.hint && (
            <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
              {item.hint}
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
