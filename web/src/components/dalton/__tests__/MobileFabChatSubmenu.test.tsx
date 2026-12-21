import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { I18nextProvider } from 'react-i18next';
import i18n from '@/i18n';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { MobileFabChat } from '@/components/ui/mobile-fab-chat';
import { useToolbarItems } from '@/components/ui/chat-input.toolbar';

function ScopeSubmenuHarness({ onCollapse }: { onCollapse: () => void }) {
  const items = useToolbarItems({
    subagentsAllowed: null,
    onToggleSubagents: vi.fn(),
    watchMode: false,
    setWatchMode: vi.fn(),
    marketWatchEnabled: false,
    workspaces: [{ workspace_id: 'ws-1', name: 'Alpha Workspace', is_home: false }],
    selectedWorkspaceId: 'ws-1',
    onWorkspaceChange: vi.fn(),
    scope: 'workspace',
    onScopeChange: vi.fn(),
  });
  const scopeItem = items.find((item) => item.id === 'scope');

  return (
    <MobileFabChat expanded onExpand={vi.fn()} onCollapse={onCollapse}>
      <div>
        <DropdownMenu open>
          <DropdownMenuTrigger asChild>
            <button type="button">More</button>
          </DropdownMenuTrigger>
          <DropdownMenuContent>{scopeItem?.menu()}</DropdownMenuContent>
        </DropdownMenu>
      </div>
    </MobileFabChat>
  );
}

describe('MobileFabChat with toolbar scope submenu (X-03)', () => {
  it('does not collapse when pressing pointerdown inside the portaled workspace submenu', async () => {
    const onCollapse = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <ScopeSubmenuHarness onCollapse={onCollapse} />
      </I18nextProvider>,
    );

    const subTrigger = await screen.findByRole('menuitem', { name: /Alpha Workspace/i });
    subTrigger.focus();
    fireEvent.keyDown(subTrigger, { key: 'ArrowRight' });

    const submenu = await screen.findByRole('menu', { name: /Alpha Workspace/i });
    expect(submenu).toHaveAttribute('data-click-outside-ignore');

    const item = submenu.querySelector('[role="menuitem"]')!;
    expect(item).toBeTruthy();
    fireEvent.pointerDown(item);
    expect(onCollapse).not.toHaveBeenCalled();

    // Outside click still collapses the floating chat panel.
    fireEvent.pointerDown(document.body);
    expect(onCollapse).toHaveBeenCalledTimes(1);
  });
});
