import { describe, it, expect, vi, beforeEach } from 'vitest';
import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import ConfirmDialog from '../confirm-dialog';

// DALTON-HOOK(watchlist-confirm): mutable mobile flag for swipe-dismiss guard test
const { isMobileState } = vi.hoisted(() => ({ isMobileState: { value: false } }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (k: string) => ({ 'common.cancel': 'Cancel', 'common.close': 'Close' })[k] ?? k }),
}));
vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => isMobileState.value }));

beforeEach(() => {
  isMobileState.value = false;
});

function Harness({ onConfirm }: { onConfirm: () => void }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>Open</button>
      <ConfirmDialog open={open} title="Save changes" message="Save?" confirmLabel="Save" onConfirm={onConfirm} onOpenChange={setOpen} focusConfirm />
    </>
  );
}

async function openFromKeyboard() {
  const opener = screen.getByRole('button', { name: 'Open' });
  opener.focus();
  act(() => { opener.click(); });
  await screen.findByRole('dialog');
  return opener;
}

describe('ConfirmDialog', () => {
  it('opens on the confirm button, so Enter confirms', async () => {
    const onConfirm = vi.fn();
    render(<Harness onConfirm={onConfirm} />);
    await openFromKeyboard();

    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Save' }));
  });

  it('hands focus back to what opened it after a keyboard answer', async () => {
    // It opens from state with no Dialog.Trigger for Radix to return to, so
    // focus used to land on <body> and a keyboard user lost their place.
    const onConfirm = vi.fn();
    render(<Harness onConfirm={onConfirm} />);
    const opener = await openFromKeyboard();

    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(opener));
    expect(onConfirm).not.toHaveBeenCalled();
  });

  // DALTON-HOOK(watchlist-confirm): lock closeDisabled behavior on cancel, close, and mobile swipe-to-dismiss
  it('disables cancel, close, and mobile sheet swipe-to-dismiss when closeDisabled is true', async () => {
    isMobileState.value = true;
    const onOpenChange = vi.fn();
    render(
      <ConfirmDialog
        open
        title="Delete preset"
        message="Delete?"
        confirmLabel="Delete"
        confirmDisabled
        closeDisabled
        onOpenChange={onOpenChange}
      />,
    );

    await act(async () => {
      await import('../dialog-swipe');
    });
    const dialog = await screen.findByRole('dialog');
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' }) as HTMLButtonElement;
    const confirmBtn = screen.getByRole('button', { name: 'Delete' }) as HTMLButtonElement;
    expect(cancelBtn.disabled).toBe(true);
    expect(confirmBtn.disabled).toBe(true);

    fireEvent.click(cancelBtn);
    expect(onOpenChange).not.toHaveBeenCalled();

    // Let the lazy DialogSwipe attach, as it would if enabled
    await act(async () => {
      await vi.dynamicImportSettled();
    });
    const body = dialog.querySelector('[data-slot="sheet-body"]') as HTMLElement;
    expect(body).not.toBeNull();
    fireEvent.touchStart(body, { touches: [{ clientX: 100, clientY: 100 }], changedTouches: [{ clientX: 100, clientY: 100 }] });
    fireEvent.touchMove(body, { touches: [{ clientX: 100, clientY: 120 }], changedTouches: [{ clientX: 100, clientY: 120 }] });
    fireEvent.touchMove(body, { touches: [{ clientX: 100, clientY: 320 }], changedTouches: [{ clientX: 100, clientY: 320 }] });
    expect(dialog.style.translate).toBe('');
    fireEvent.touchEnd(body, { changedTouches: [{ clientX: 100, clientY: 320 }], touches: [] });
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('takes one yes, however often it is pressed while that is under way', async () => {
    let done = () => {};
    const onConfirm = vi.fn(() => new Promise<void>((resolve) => { done = resolve; }));
    const onOpenChange = vi.fn();
    render(<ConfirmDialog open title="Stop?" message="m" confirmLabel="Stop" onConfirm={onConfirm} onOpenChange={onOpenChange} />);
    const yes = screen.getByRole('button', { name: 'Stop' });
    fireEvent.click(yes);
    fireEvent.click(yes);
    expect(onConfirm).toHaveBeenCalledOnce();
    expect(onOpenChange).not.toHaveBeenCalled();
    done();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledExactlyOnceWith(false));
    expect(yes).toBeEnabled();
  });
});
