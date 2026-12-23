import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, act } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { DesktopMenuCommand } from '@/lib/desktop';
import MenuCommandHandler from '@/lib/desktopMenuCommands/MenuCommandHandler';

let listener: ((payload: { command: DesktopMenuCommand; path?: string }) => void) | null = null;
let mockCanStartThread = true;
let mockWorkspaceId: string | undefined = 'colleague-ws-1';
const mockNewThread = vi.fn();

vi.mock('@/lib/desktop', () => ({
  canDesktopSettings: () => false,
  onMenuCommand: (cb: (payload: { command: DesktopMenuCommand; path?: string }) => void) => {
    listener = cb;
    return () => {
      listener = null;
    };
  },
  setMenuCommands: vi.fn(),
}));

vi.mock('@/components/CreateWorkspaceHost', () => ({
  useOpenCreateWorkspace: () => undefined,
}));

vi.mock('@/components/CommandPalette/newWork', () => ({
  usePlace: () => ({
    workspaceId: mockWorkspaceId,
    pending: false,
    canStartThread: mockCanStartThread,
    where: 'Analyst in Colleague WS',
  }),
  useNewThread: () => mockNewThread,
}));

vi.mock('@/hooks/useHomeWorkspace', () => ({
  homeWorkspaceQuery: () => ({ queryKey: ['workspaces', 'home'], queryFn: async () => ({ workspace_id: 'home-ws' }) }),
}));

vi.mock('@/hooks/useDesktopPacks', () => ({ useDesktopPacks: () => undefined }));
vi.mock('@/hooks/useServerPacks', () => ({ useServerPacks: () => new Set<string>() }));
vi.mock('@/components/nav/useNavItems', () => ({ useShellGates: () => ({}) }));
vi.mock('virtual:packs/shell', () => ({ default: [] }));

function RouteProbe() {
  const loc = useLocation();
  return <output data-testid="route">{loc.pathname}</output>;
}

describe('MenuCommandHandler new-thread permission guard', () => {
  beforeEach(() => {
    listener = null;
    mockNewThread.mockClear();
    mockWorkspaceId = 'colleague-ws-1';
    mockCanStartThread = true;
  });

  function renderHandler() {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/chat/colleague-ws-1']}>
          <MenuCommandHandler />
          <RouteProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it('navigates to /chat when in a read-only colleague workspace', () => {
    mockCanStartThread = false;
    const { getByTestId } = renderHandler();
    expect(listener).not.toBeNull();
    act(() => {
      listener!({ command: 'new-thread' });
    });
    expect(mockNewThread).not.toHaveBeenCalled();
    expect(getByTestId('route').textContent).toBe('/chat');
  });

  it('starts a new thread normally when workspace is writable', () => {
    mockCanStartThread = true;
    renderHandler();
    expect(listener).not.toBeNull();
    act(() => {
      listener!({ command: 'new-thread' });
    });
    expect(mockNewThread).toHaveBeenCalledTimes(1);
    expect(mockNewThread).toHaveBeenCalledWith('colleague-ws-1');
  });
});
