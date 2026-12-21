import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import type { CapabilityId } from '@/hooks/useCapabilities';

const h = vi.hoisted(() => ({
  callerTier: 'admin' as 'admin' | 'internal' | 'external',
  capabilities: new Set<CapabilityId>(),
}));

vi.mock('@/config/daltonAuth', () => ({
  DALTON_AUTH_MODE: 'local',
  isDaltonAuth: true,
  isDaltonLocalAuth: true,
  isDaltonSupabaseAuth: false,
  getIsDaltonAuth: () => true,
  DEFAULT_DALTON_INVITE_EMAIL_DOMAIN: 'team.dalton.local',
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: 'core' as const,
      capabilities: h.capabilities,
      hasCapability: (req: Parameters<typeof actual.hasRequiredCapability>[1]) =>
        actual.hasRequiredCapability(h.capabilities, req),
      brandName: 'Dalton',
      fingerprint: 'test-fp',
      tickerLogosEnabled: false,
      artifactCommentsEnabled: false,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: true,
      isEverflowBuild: false,
    }),
  };
});

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const isAdmin = h.callerTier === 'admin';
    const isInternal = h.callerTier === 'admin' || h.callerTier === 'internal';
    const isExternal = h.callerTier === 'external';
    const snapshot = {
      tier: h.callerTier,
      status: 'ready' as const,
      authMode: 'local' as const,
      isPlatform: false,
      isKnown: true,
      isConfirming: false,
      isMultiUserAuth: true,
      isSingleUserOss: false,
      isAdmin,
      isInternal,
      isExternal,
      canActAsOwner: isInternal,
      canPublishPublic: isAdmin,
      canInvite: isInternal,
      isTeamCredentialsShared: false,
      canManageCredentials: isAdmin,
      isPm: isAdmin,
      colleagueSharingEnabled: false,
    };
    return {
      ...snapshot,
      getLatestIdentity: () => snapshot,
      isConfirmingNow: () => false,
      revalidate: vi.fn(async () => {}),
    };
  },
}));

vi.mock('@/lib/dalton/personalIntegrationsApi', () => ({
  useHasPersonalIntegrations: () => false,
}));

vi.mock('@/hooks/useFeatures', () => ({
  useFeatures: () => ({ data: undefined }),
  isFeatureEnabled: () => false,
}));

vi.mock('@/hooks/useServerPacks', () => ({
  useServerPacks: () => new Set<string>(),
}));

vi.mock('@/components/AccountPortal/PortalHost', () => ({
  usePortalHost: () => null,
}));

vi.mock('@/components/Sidebar/SidebarReveal', () => ({
  SidebarReveal: () => null,
}));

import { SettingsRail } from '../../../components/SettingsRail';

function navHrefs(container: HTMLElement): string[] {
  return [...container.querySelectorAll('.settings-rail-nav a')].map((a) => a.getAttribute('href') ?? '');
}

describe('SettingsRail single nav role filtering', () => {
  beforeEach(() => {
    h.capabilities = new Set<CapabilityId>();
    h.callerTier = 'admin';
  });

  it('renders a single nav element shared across wide sidebar and narrow pill bar', () => {
    const { container } = renderWithProviders(
      <SettingsRail view={{ kind: 'section', section: 'teamSkills' }} />,
    );
    expect(container.querySelectorAll('.settings-rail-nav')).toHaveLength(1);
    expect(screen.getByRole('navigation')).toBeInTheDocument();
  });

  it('hides all admin/internal team tabs from external members while keeping read-only teamSkills', () => {
    h.callerTier = 'external';
    const { container } = renderWithProviders(
      <SettingsRail view={{ kind: 'section', section: 'teamSkills' }} />,
    );
    const hrefs = navHrefs(container);
    expect(hrefs).not.toContain('/settings?tab=teamModels');
    expect(hrefs).not.toContain('/settings?tab=teamMembers');
    expect(hrefs).not.toContain('/settings?tab=teamChannels');
    expect(hrefs).not.toContain('/settings?tab=dataSourceAccess');
    expect(hrefs).not.toContain('/settings?tab=deploymentCredentials');
    expect(hrefs).toContain('/settings?tab=teamSkills');
  });

  it('hides admin-only team tabs from internal members while keeping minTier internal teamMembers', () => {
    h.callerTier = 'internal';
    const { container } = renderWithProviders(
      <SettingsRail view={{ kind: 'section', section: 'teamSkills' }} />,
    );
    const hrefs = navHrefs(container);
    expect(hrefs).not.toContain('/settings?tab=teamModels');
    expect(hrefs).not.toContain('/settings?tab=dataSourceAccess');
    expect(hrefs).not.toContain('/settings?tab=deploymentCredentials');
    expect(hrefs).not.toContain('/settings?tab=teamChannels');
    // Intentional by sections.ts (minTier: 'internal') so internal members can issue external invites.
    expect(hrefs).toContain('/settings?tab=teamMembers');
    expect(hrefs).toContain('/settings?tab=teamSkills');
  });

  it('shows all team management tabs to administrators', () => {
    h.callerTier = 'admin';
    const { container } = renderWithProviders(
      <SettingsRail view={{ kind: 'section', section: 'teamSkills' }} />,
    );
    const hrefs = navHrefs(container);
    expect(hrefs).toContain('/settings?tab=teamModels');
    expect(hrefs).toContain('/settings?tab=teamMembers');
    expect(hrefs).toContain('/settings?tab=teamChannels');
    expect(hrefs).toContain('/settings?tab=dataSourceAccess');
    expect(hrefs).toContain('/settings?tab=deploymentCredentials');
    expect(hrefs).toContain('/settings?tab=teamSkills');
  });
});
