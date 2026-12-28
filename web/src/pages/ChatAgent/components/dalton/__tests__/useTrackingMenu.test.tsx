import { describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { QueryClientProvider } from '@tanstack/react-query';
import { BotHeaderMenu } from '../../bots/BotChatHeader';
import { botsClient, makeBot } from '../../bots/__tests__/fixtures';

vi.mock('../WorkspaceTrackingToggle', async () => {
  const { DropdownMenuItem } = await import('@/components/ui/dropdown-menu');
  const { PopoverContent } = await import('@/components/ui/popover');
  return {
    WorkspaceTrackingMenuItem: ({ onSelect }: { onSelect: () => void }) => (
      <DropdownMenuItem onSelect={onSelect}>Auto-tracking</DropdownMenuItem>
    ),
    WorkspaceTrackingPopoverContent: ({ workspaceId }: { workspaceId: string }) => (
      <PopoverContent>Tracking {workspaceId}</PopoverContent>
    ),
  };
});

const bot = makeBot({ name: 'Max' });

function renderMenu(tracking: { workspaceId: string; readOnly: boolean } | null) {
  return render(
    <QueryClientProvider client={botsClient({ bots: [bot] })}>
      <MemoryRouter>
        <BotHeaderMenu bot={bot} name="Max" threadId={null} workspaceId="ws-1" tracking={tracking} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('company tracking in the phone bot menu', () => {
  it('opens the tracking popover from the menu', async () => {
    const user = userEvent.setup();
    renderMenu({ workspaceId: 'ws-1', readOnly: false });
    await user.click(screen.getByRole('button', { name: 'Options for Max' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Auto-tracking' }));
    await waitFor(() => expect(screen.getByRole('dialog')).toHaveTextContent('Tracking ws-1'));
  });

  it('has no tracking item outside a company workspace', async () => {
    const user = userEvent.setup();
    renderMenu(null);
    await user.click(screen.getByRole('button', { name: 'Options for Max' }));
    await screen.findByRole('menuitem', { name: 'Bot settings' });
    expect(screen.queryByRole('menuitem', { name: 'Auto-tracking' })).toBeNull();
  });
});
