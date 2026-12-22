import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import i18n from 'i18next';
import ChatInput from '@/components/ui/chat-input';
import { ChatInputRegistry, ContextBus } from '@/lib/contextBus';

vi.mock('@/pages/ChatAgent/utils/api', () => ({
  getSkills: vi.fn().mockResolvedValue([
    { name: 'qa-test-skill', command: 'qa-test-skill', description: 'Team QA skill', origin: 'org', catalog_item_id: null },
    { name: 'catalog-skill', command: 'catalog-skill', description: 'Org catalog skill', origin: 'org', catalog_item_id: 'cat-123' },
    { name: 'my-user-skill', command: 'my-user-skill', description: 'Personal skill', origin: 'user' },
    { name: 'ws-skill', command: 'ws-skill', description: 'Workspace skill', origin: 'workspace' },
    { name: 'builtin-skill', command: 'builtin-skill', description: 'Platform skill', origin: 'platform' },
  ]),
  getModelMetadata: vi.fn().mockResolvedValue({}),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({ data: undefined, isLoading: false }),
}));

vi.mock('@/components/ui/use-toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
  toast: vi.fn(),
}));

function renderInput() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ChatInput onSend={vi.fn()} onAction={vi.fn()} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function rowFor(command: string): Element | undefined {
  return Array.from(document.querySelectorAll('.mention-autocomplete-item')).find(
    (el) => el.querySelector('.slash-cmd-name')?.textContent === command,
  );
}

describe('TeamSkillBadge in ChatInput slash menu', () => {
  beforeEach(() => {
    ContextBus.__resetForTests();
    ChatInputRegistry.__resetForTests();
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    ContextBus.__resetForTests();
    ChatInputRegistry.__resetForTests();
  });

  it('shows the short read-only marker only for deployment team skills (excluding org catalog skills)', async () => {
    renderInput();
    const textarea = document.querySelector('textarea')!;
    fireEvent.change(textarea, { target: { value: '/', selectionStart: 1 } });

    await waitFor(() => {
      expect(rowFor('/qa-test-skill')).toBeTruthy();
      expect(rowFor('/catalog-skill')).toBeTruthy();
    });

    const orgRow = rowFor('/qa-test-skill')!;
    const orgBadge = orgRow.querySelector('[data-testid="slash-team-skill-badge"]');
    expect(orgBadge).not.toBeNull();
    expect(orgBadge?.textContent).toBe(i18n.t('chatView:chat.slashCommand.teamSkillReadOnly'));
    expect(orgBadge?.getAttribute('title')).toBe(i18n.t('chatView:chat.slashCommand.teamSkillReadOnlyTitle'));

    for (const other of ['/catalog-skill', '/my-user-skill', '/ws-skill', '/builtin-skill', '/compact']) {
      const row = rowFor(other);
      expect(row).toBeTruthy();
      expect(row!.querySelector('[data-testid="slash-team-skill-badge"]')).toBeNull();
    }
  });
});
