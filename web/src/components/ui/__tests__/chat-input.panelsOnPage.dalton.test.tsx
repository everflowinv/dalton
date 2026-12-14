// DALTON-HOOK(mobile-web): a composer inside a card that clips overflow floats its phone panels on the page.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import ChatInput from '../chat-input';
import type { Workspace } from '../chat-input.types';

vi.mock('@/pages/ChatAgent/utils/api', () => ({
  getSkills: vi.fn().mockResolvedValue([]),
  getModelMetadata: vi.fn().mockResolvedValue({}),
}));
vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({ preferences: undefined, isLoading: false }),
}));
vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => true,
  getIsMobileSnapshot: () => true,
}));

const workspaces = [{ workspace_id: 'ws-1', name: 'Desk 1' }] as Workspace[];

function openWorkspacePanel() {
  const pill = screen
    .getAllByRole('button')
    .find((b) => b.getAttribute('aria-expanded') === 'false' && b.textContent?.includes('Desk 1'));
  expect(pill).toBeTruthy();
  fireEvent.click(pill!);
  return screen.getByRole('dialog');
}

function renderComposer(panelsOnPage: boolean) {
  return renderWithProviders(
    <ChatInput
      onSend={vi.fn()}
      scope="workspace"
      onScopeChange={vi.fn()}
      workspaces={workspaces}
      selectedWorkspaceId="ws-1"
      onWorkspaceChange={vi.fn()}
      panelsOnPage={panelsOnPage}
    />,
  );
}

describe('composer panels on a phone', () => {
  afterEach(() => vi.restoreAllMocks());

  it('stay inside the composer by default', () => {
    const { container } = renderComposer(false);
    const dialog = openWorkspacePanel();
    expect(container.querySelector('.chat-input-container')?.contains(dialog)).toBe(true);
  });

  it('float on the page when the host clips overflow', () => {
    const { container } = renderComposer(true);
    const dialog = openWorkspacePanel();
    expect(container.querySelector('.chat-input-container')?.contains(dialog)).toBe(false);
  });
});
