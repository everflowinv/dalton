import { describe, expect, it, vi, beforeEach } from 'vitest';
import { screen } from '@testing-library/react';
import { Routes, Route } from 'react-router';
import { renderWithProviders } from '@/test/utils';
import type { ConfiguredProvider } from '@/hooks/useConfiguredProviders';

const state = vi.hoisted(() => ({
  providers: [] as ConfiguredProvider[],
  isLoading: false,
  team: { isShared: true, canDisconnect: true, canManage: true, isPm: true, canInvite: true },
}));

vi.mock('@/hooks/useConfiguredProviders', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useConfiguredProviders')>()),
  useConfiguredProviders: () => ({
    providers: state.providers,
    configuredSet: new Set(state.providers.map((p) => p.provider)),
    isLoading: state.isLoading,
  }),
}));

vi.mock('@/hooks/useTeamCredentials', () => ({
  useTeamCredentials: () => state.team,
}));

vi.mock('@/config/daltonAuth', () => ({
  isDaltonAuth: true,
  getIsDaltonAuth: () => true,
}));

vi.mock('@/components/modelAccess/DeviceConnect', () => ({
  DeviceConnect: () => <div data-testid="personal-device-connect" />,
}));

vi.mock('@/components/modelAccess/ClaudeConnect', () => ({
  ClaudeConnect: () => <div data-testid="personal-claude-connect" />,
}));

vi.mock('@/components/dalton/AntigravityConnect', () => ({
  AntigravityConnect: () => <div data-testid="personal-antigravity-connect" />,
}));

import { SubscriptionConnect } from '@/pages/Setup/steps/connectStep/SubscriptionConnect';
import { SetupConnectedProviderAction } from '../TeamCredentialHint';

function renderSubscriptionConnect(provider: 'codex-oauth' | 'claude-oauth') {
  return renderWithProviders(
    <Routes>
      <Route
        path="/setup/connect"
        element={<SubscriptionConnect state={{ method: 'oauth', provider, displayName: provider }} />}
      />
    </Routes>,
    { route: '/setup/connect' },
  );
}

describe('TeamCredentialHint & SetupSubscriptionConnectGuard', () => {
  beforeEach(() => {
    state.providers = [];
    state.isLoading = false;
    state.team = { isShared: true, canDisconnect: true, canManage: true, isPm: true, canInvite: true };
  });

  it('blocks personal OAuth sign-in in Setup when a team-sourced subscription needs reauth', () => {
    state.providers = [
      {
        provider: 'codex-oauth',
        display_name: 'ChatGPT',
        access_type: 'oauth',
        state: 'needs_reauth',
        source: 'team',
      },
    ];

    renderSubscriptionConnect('codex-oauth');

    expect(screen.queryByTestId('personal-device-connect')).not.toBeInTheDocument();
    const hint = screen.getByText(/Settings .* Team Management .* Models & Providers/);
    expect(hint).toBeInTheDocument();
    expect(hint.className).not.toContain('shrink-0');
    expect(hint.className).toContain('min-w-0');
  });

  it('blocks personal Claude sign-in in Setup when team-sourced claude-oauth is needs_reauth', () => {
    state.providers = [
      {
        provider: 'claude-oauth',
        display_name: 'Claude',
        access_type: 'oauth',
        state: 'needs_reauth',
        source: 'team',
      },
    ];

    renderSubscriptionConnect('claude-oauth');

    expect(screen.queryByTestId('personal-claude-connect')).not.toBeInTheDocument();
    expect(screen.getByText(/Settings .* Team Management .* Models & Providers/)).toBeInTheDocument();
  });

  it('allows personal OAuth sign-in in Setup when the subscription is personal (not team-sourced)', () => {
    state.providers = [
      {
        provider: 'codex-oauth',
        display_name: 'ChatGPT',
        access_type: 'oauth',
        state: 'needs_reauth',
        source: 'personal',
      },
    ];

    renderSubscriptionConnect('codex-oauth');

    expect(screen.getByTestId('personal-device-connect')).toBeInTheDocument();
  });

  it('SetupConnectedProviderAction renders wrappable hint without shrink-0 for team-sourced entries', () => {
    const onRemove = vi.fn();
    renderWithProviders(
      <SetupConnectedProviderAction
        provider={{
          provider: 'codex-oauth',
          display_name: 'ChatGPT',
          access_type: 'oauth',
          state: 'needs_reauth',
          source: 'team',
        }}
        canRemove={true}
        onRemove={onRemove}
      />,
    );

    expect(screen.queryByRole('button')).not.toBeInTheDocument();
    const hint = screen.getByText(/Settings .* Team Management .* Models & Providers/);
    expect(hint.className).not.toContain('shrink-0');
    expect(hint.className).toContain('min-w-0');
    expect(hint.className).toContain('basis-full');
  });
});
