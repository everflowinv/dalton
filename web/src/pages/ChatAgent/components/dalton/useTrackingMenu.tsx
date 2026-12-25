import { useRef, useState, type ReactElement } from 'react';
import { Popover, PopoverAnchor } from '@/components/ui/popover';
import { WorkspaceTrackingMenuItem, WorkspaceTrackingPopoverContent } from './WorkspaceTrackingToggle';

export interface TrackingMenuTarget {
  workspaceId: string;
  readOnly: boolean;
}

/**
 * Company-workspace tracking inside a phone header's menu: an item that opens
 * the tracking popover from the menu's own button once the menu has closed.
 */
export function useTrackingMenu(target: TrackingMenuTarget | null): {
  anchorRef: React.RefObject<HTMLButtonElement | null>;
  item: ReactElement | null;
  popover: ReactElement | null;
  /** The menu hands focus back as it closes; true when the popover takes it. */
  takesFocus: (event: Event) => boolean;
} {
  const anchorRef = useRef<HTMLButtonElement | null>(null);
  const picked = useRef(false);
  const [open, setOpen] = useState(false);
  return {
    anchorRef,
    item: target && <WorkspaceTrackingMenuItem {...target} onSelect={() => { picked.current = true; }} />,
    popover: target && (
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverAnchor virtualRef={anchorRef as React.RefObject<HTMLButtonElement>} />
        <WorkspaceTrackingPopoverContent {...target} />
      </Popover>
    ),
    takesFocus: (event) => {
      if (!picked.current) return false;
      picked.current = false;
      event.preventDefault();
      setOpen(true);
      return true;
    },
  };
}
