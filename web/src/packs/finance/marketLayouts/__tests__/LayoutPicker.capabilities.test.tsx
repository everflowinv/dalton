import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, renderHook, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { LayoutPicker } from '../LayoutPicker';
import { useLayoutLibrary } from '../useMarketLayouts';
import { listLayouts } from '../library';

const capState = vi.hoisted(() => ({
  computerCli: false,
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    hasCapability: (id: string) => id === 'computer_cli' && capState.computerCli,
  }),
}));

vi.mock('../library', async (importActual) => {
  const actual = await importActual<typeof import('../library')>();
  return {
    ...actual,
    listLayouts: vi.fn().mockResolvedValue([]),
  };
});

// DALTON-HOOK(computer-cli-guard): test LayoutPicker gating via computer_cli capability.
describe('LayoutPicker: computer_cli capability gating', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listLayouts).mockResolvedValue([]);
  });

  function mountPicker(ask: (explore?: boolean) => void) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result, unmount: unmountHook } = renderHook(
      () => useLayoutLibrary('pattern-explorer', vi.fn(), null, 'NVDA'),
      { wrapper },
    );
    const view = render(<LayoutPicker library={result.current} ask={ask} />, { wrapper });
    return {
      cleanup: () => {
        view.unmount();
        unmountHook();
        client.clear();
      },
    };
  }

  it('hides agent layout create/refine actions when computer_cli is false while keeping manual save/edit open', async () => {
    capState.computerCli = false;
    const ask = vi.fn();
    const { cleanup } = mountPicker(ask);
    try {
      fireEvent.click(document.querySelector('.layout-switch')!);

      // Manual edit/save, single chart, and import remain available.
      const editBtn = await screen.findByText(/· Pattern explorer/);
      expect(editBtn).toBeVisible();
      expect(document.querySelector('.layout-ask')).toBeNull();
      expect(screen.queryByRole('button', { name: /Customize with agent|Create with agent/i })).toBeNull();
      expect(screen.queryByRole('button', { name: /Explore ideas with agent/i })).toBeNull();

      // Opening the manual layout editor still works.
      fireEvent.click(editBtn);
      expect(document.querySelector('.layout-editor')).not.toBeNull();
      expect(ask).not.toHaveBeenCalled();
    } finally {
      cleanup();
    }
  });

  it('shows agent layout refine and explore actions when computer_cli is true', async () => {
    capState.computerCli = true;
    const ask = vi.fn();
    const { cleanup } = mountPicker(ask);
    try {
      fireEvent.click(document.querySelector('.layout-switch')!);

      const askBtn = screen.getByRole('button', { name: /Customize with agent/i });
      const exploreBtn = screen.getByRole('button', { name: /Explore ideas with agent/i });
      expect(askBtn).toBeVisible();
      expect(exploreBtn).toBeVisible();
      fireEvent.click(askBtn);
      expect(ask).toHaveBeenCalledWith();
    } finally {
      cleanup();
    }
  });
});
