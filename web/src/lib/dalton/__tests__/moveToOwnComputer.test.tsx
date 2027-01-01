import { screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { renderWithProviders } from '@/test/utils';
import type { Computer } from '@/types/api';

vi.mock('@/config/brand', async (importOriginal) => {
  const { daltonBuildMock } = await import('@/test/mocks/daltonAuth');
  return daltonBuildMock(importOriginal, () => true);
});

const computer = (computer_id: string, name: string, kind: string): Computer => ({
  computer_id, user_id: 'u1', kind, name, status: 'running', resource_tier: 'standard', is_always_on: false,
  is_primary: false, workspace_count: 1, root_dir: '/home/me', provider_ref: 'ref', spec_change: null, ssh: null,
});
const CLOUD = computer('a', 'Alpha', 'docker');
const api = vi.hoisted(() => ({ target: null as unknown }));

vi.mock('@/pages/ChatAgent/utils/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/pages/ChatAgent/utils/api')>()),
  getComputers: vi.fn(async () => ({ computers: [CLOUD, api.target], total: 2 })),
  getComputerProviders: vi.fn(async () => ({ providers: [], default: 'docker' })),
  getComputerMove: vi.fn(async () => null),
  getComputerMoveNeeds: vi.fn(async () => ({ new_bytes: 1, beside_bytes: 1 })),
}));

import MoveComputerDialog from '@/pages/ChatAgent/components/MoveComputerDialog';

describe('moving a whole computer in a Dalton build', () => {
  it("says what stays on the server when it goes to the member's own machine", async () => {
    api.target = computer('b', 'Laptop', 'ssh');
    renderWithProviders(<MoveComputerDialog computer={CLOUD} onClose={vi.fn()} />);
    expect(await screen.findByTestId('move-to-own-computer-notice')).toHaveTextContent(/isn't deleted automatically.*stop being shared/);
  });

  it('says nothing of it between cloud computers', async () => {
    api.target = computer('b', 'Beta', 'docker');
    renderWithProviders(<MoveComputerDialog computer={CLOUD} onClose={vi.fn()} />);
    await screen.findByRole('button', { name: /Beta/ });
    expect(screen.queryByTestId('move-to-own-computer-notice')).toBeNull();
  });
});
