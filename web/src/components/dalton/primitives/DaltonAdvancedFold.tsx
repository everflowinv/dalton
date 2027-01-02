import { useId, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Disclosure } from '@/components/ui/Disclosure';
import { FoldArrow } from '@/components/ui/fold-arrow';

export interface DaltonAdvancedFoldProps {
  children: ReactNode;
  /** Toggle text; defaults to the shared "Advanced" label. */
  label?: string;
  defaultOpen?: boolean;
  /** Controlled open state, for a page that opens the fold from elsewhere. */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  className?: string;
  testId?: string;
}

/** A fold that starts shut, for settings most people leave as they are. */
export function DaltonAdvancedFold({
  children,
  label,
  defaultOpen = false,
  open: openProp,
  onOpenChange,
  className,
  testId,
}: DaltonAdvancedFoldProps) {
  const { t } = useTranslation();
  const [openState, setOpenState] = useState(defaultOpen);
  const open = openProp ?? openState;
  const toggle = () => {
    setOpenState(!open);
    onOpenChange?.(!open);
  };
  const panelId = useId();
  return (
    <div className={className} data-testid={testId}>
      <Button
        type="button"
        variant="ghost"
        size="xs"
        className="gap-1 px-1.5"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={toggle}
        data-testid={testId ? `${testId}-toggle` : undefined}
      >
        <FoldArrow open={open} />
        <span>{label ?? t('dalton.common.advanced', { defaultValue: '高级' })}</span>
      </Button>
      <Disclosure open={open} id={panelId}>
        <div className="space-y-2.5 pt-2">{children}</div>
      </Disclosure>
    </div>
  );
}
