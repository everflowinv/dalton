import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { MemoryRouter, useLocation } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import type { TeamSkillsListResponse } from '@/lib/dalton/teamSkills';
import { queryKeys } from '@/lib/queryKeys';
import DaltonTeamSkillsPanel from '../DaltonTeamSkillsPanel';

const h = vi.hoisted(() => ({
  identity: {
    status: 'ready' as const,
    tier: 'admin' as 'admin' | 'internal' | 'external' | 'unknown',
    isAdmin: true,
    isInternal: true,
    isExternal: false,
    isSingleUserOss: false,
    isMultiUserAuth: true,
    authMode: 'supabase' as 'local' | 'supabase' | 'oss' | 'unknown',
    canActAsOwner: true,
    canPublishPublic: true,
    canInvite: true,
    isPm: false,
    revalidate: vi.fn<() => Promise<void>>().mockResolvedValue(undefined),
  },
  fetchTeamSkills: vi.fn<() => Promise<TeamSkillsListResponse>>(),
  fetchTeamSkillContent: vi.fn(),
  uploadTeamSkill: vi.fn(),
  deleteTeamSkill: vi.fn(),
  invalidateSkillFanout: vi.fn(),
  toast: vi.fn(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => h.identity,
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => false,
}));

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/hooks/useSkills', () => ({
  invalidateSkillFanout: (qc: QueryClient) => h.invalidateSkillFanout(qc),
}));

vi.mock('@/components/ui/use-toast', () => ({
  toast: (arg: unknown) => h.toast(arg),
}));

vi.mock('@/lib/dalton/teamSkills', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/teamSkills')>();
  return {
    ...actual,
    fetchTeamSkills: () => h.fetchTeamSkills(),
    fetchTeamSkillContent: (name: string, path?: string) => h.fetchTeamSkillContent(name, path),
    uploadTeamSkill: (file: File, onProgress?: ((percent: number) => void) | null) =>
      h.uploadTeamSkill(file, onProgress),
    deleteTeamSkill: (name: string) => h.deleteTeamSkill(name),
  };
});

const BASE_LIST: TeamSkillsListResponse = {
  team_skills: [
    {
      name: 'team-brief',
      description: 'Team briefing helper',
      command: 'team-brief',
      origin: 'org',
      size_bytes: 2048,
      file_count: 2,
      content_hash: `sha256:${'a'.repeat(64)}`,
      uploaded_by: 'admin-1',
      created_at: '2026-12-21T00:00:00Z',
      updated_at: '2026-12-21T00:00:00Z',
    },
  ],
  builtin_skills: [
    {
      name: 'builtin-doc',
      description: 'Built-in doc skill',
      command: 'doc-alias',
      origin: 'platform',
      readonly: true,
    },
  ],
  limits: {
    max_upload_bytes: 2 * 1024 * 1024,
    max_stored_bytes: null,
    max_files: 64,
    max_file_bytes: 1024 * 1024,
    max_unpacked_bytes: 8 * 1024 * 1024,
    max_skill_md_bytes: 64 * 1024,
  },
};

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{loc.pathname}</div>;
}

function renderPanel(qc?: QueryClient) {
  const client = qc ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/settings?tab=team-skills']}>
          <DaltonTeamSkillsPanel />
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

describe('DaltonTeamSkillsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.identity = {
      status: 'ready',
      tier: 'admin',
      isAdmin: true,
      isInternal: true,
      isExternal: false,
      isSingleUserOss: false,
      isMultiUserAuth: true,
      authMode: 'supabase',
      canActAsOwner: true,
      canPublishPublic: true,
      canInvite: true,
      isPm: false,
      revalidate: vi.fn<() => Promise<void>>().mockResolvedValue(undefined),
    };
    h.fetchTeamSkills.mockResolvedValue(BASE_LIST);
    h.fetchTeamSkillContent.mockResolvedValue({
      name: 'team-brief',
      path: 'SKILL.md',
      content: '---\nname: team-brief\n---\n\n# Team Brief\n',
      size: 40,
      files: [{ path: 'SKILL.md', size: 40 }],
    });
  });

  it('shows read-only notice and hides upload button for internal, external, and OSS single-user mode', async () => {
    for (const patch of [
      { tier: 'internal' as const, isAdmin: false, isInternal: true, isExternal: false, isSingleUserOss: false, authMode: 'supabase' as const },
      { tier: 'external' as const, isAdmin: false, isInternal: false, isExternal: true, isSingleUserOss: false, authMode: 'supabase' as const },
      { tier: 'admin' as const, isAdmin: true, isInternal: true, isExternal: false, isSingleUserOss: true, authMode: 'oss' as const },
    ]) {
      h.identity = { ...h.identity, ...patch };
      const { unmount } = renderPanel();
      expect(await screen.findByText('team-brief')).toBeInTheDocument();
      expect(screen.getByText('builtin-doc')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /上传技能|Upload a skill/i })).not.toBeInTheDocument();
      if (patch.authMode === 'oss') {
        expect(screen.getByTestId('team-skills-oss-notice')).toBeInTheDocument();
      } else {
        expect(screen.getByTestId('team-skills-readonly-notice')).toBeInTheDocument();
      }
      unmount();
    }
  });

  it('checks team and built-in name+command clashes, ignores personal skills, and stays on settings', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries');
    qc.setQueryData(queryKeys.skills.list(true, null, true), [
      {
        name: 'my-personal',
        description: 'personal copy',
        tool_count: 0,
        tools: [],
        origin: 'user',
        enabled: true,
      },
    ]);
    h.uploadTeamSkill.mockResolvedValue({
      ...BASE_LIST.team_skills[0],
      name: 'my-personal',
    });

    renderPanel(qc);
    fireEvent.click(await screen.findByRole('button', { name: /上传技能|Upload a skill/i }));
    // Cancel uses default translation namespace (never literal "common.cancel").
    expect(screen.queryByText('common.cancel')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /粘贴|Paste/i }));
    const textarea = screen.getByTestId('team-skill-upload-paste');

    // Duplicate team skill name blocks submit with team_skill_exists copy.
    fireEvent.change(textarea, {
      target: { value: '---\nname: team-brief\ndescription: Duplicate\n---\n\nBody' },
    });
    expect(screen.getByTestId('team-skill-upload-problem')).toHaveTextContent(/team-brief/);
    expect(screen.getByRole('button', { name: /^上传$|^Upload$/i })).toBeDisabled();

    // Built-in command alias clash is also blocked (matching skillUpload.ts:findClash).
    fireEvent.change(textarea, {
      target: { value: '---\nname: doc-alias\ndescription: Collides with command\n---\n\nBody' },
    });
    expect(screen.getByTestId('team-skill-upload-problem')).toHaveTextContent(/doc-alias/);
    expect(screen.getByRole('button', { name: /^上传$|^Upload$/i })).toBeDisabled();

    // Personal-named skill shows NO replace warning and uploads cleanly.
    fireEvent.change(textarea, {
      target: { value: '---\nname: my-personal\ndescription: Shared now\n---\n\nBody' },
    });
    expect(screen.queryByTestId('team-skill-upload-problem')).not.toBeInTheDocument();
    const uploadBtn = screen.getByRole('button', { name: /^上传$|^Upload$/i });
    expect(uploadBtn).toBeEnabled();
    fireEvent.click(uploadBtn);

    await waitFor(() => expect(h.uploadTeamSkill).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(h.invalidateSkillFanout).toHaveBeenCalledTimes(1));
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.dalton.teamSkills() });
    expect(screen.getByTestId('loc')).toHaveTextContent('/settings');
  });

  it('keeps retry on 502, ends confirmation with close-only on 404, and invalidates fanout', async () => {
    h.deleteTeamSkill
      .mockRejectedValueOnce(
        new ApiError('Bad Gateway', 'ERR_BAD_RESPONSE', {
          status: 502,
          statusText: 'Bad Gateway',
          headers: {},
          data: { detail: 'Could not delete archive' },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('Not Found', 'ERR_BAD_RESPONSE', {
          status: 404,
          statusText: 'Not Found',
          headers: {},
          data: { detail: 'Team skill not found' },
        }),
      );
    renderPanel();

    const nameEl = await screen.findByText('team-brief');
    fireEvent.pointerDown(nameEl.closest('.surface-cell')!.querySelector('.surface-cell-kebab')!);
    const removeItem = await screen.findByRole('menuitem', { name: /移除|Remove/i });
    fireEvent.click(removeItem);

    fireEvent.click(await screen.findByRole('button', { name: /^移除$|^Remove$/i }));
    await waitFor(() => expect(h.deleteTeamSkill).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId('team-skills-delete-error')).toBeInTheDocument();
    // 502 keeps Retry inside the open dialog.
    const retryBtn = screen.getByRole('button', { name: /重试|Retry/i });
    expect(screen.getByText('team-brief')).toBeInTheDocument();

    fireEvent.click(retryBtn);
    await waitFor(() => expect(h.deleteTeamSkill).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(/已被删除|already been removed/i)).toBeInTheDocument();
    expect(screen.queryByTestId('team-skills-delete-error')).not.toBeInTheDocument();
    // 404 ends the confirmation: no Retry or Cancel button, Close button present (plus dialog X), and fanout invalidated.
    expect(screen.queryByRole('button', { name: /重试|Retry/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^取消$|^Cancel$/i })).not.toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /^关闭$|^Close$/i }).length).toBeGreaterThanOrEqual(2);
    await waitFor(() => expect(h.invalidateSkillFanout).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(h.fetchTeamSkills).toHaveBeenCalledTimes(2));
  });

  it('closes delete dialog and refreshes identity on 403', async () => {
    h.deleteTeamSkill.mockRejectedValueOnce(
      new ApiError('Forbidden', 'ERR_BAD_RESPONSE', {
        status: 403,
        statusText: 'Forbidden',
        headers: {},
        data: { detail: { code: 'admin_required', message: 'Admin required' } },
      }),
    );
    renderPanel();

    const nameEl = await screen.findByText('team-brief');
    fireEvent.pointerDown(nameEl.closest('.surface-cell')!.querySelector('.surface-cell-kebab')!);
    fireEvent.click(await screen.findByRole('menuitem', { name: /移除|Remove/i }));
    fireEvent.click(await screen.findByRole('button', { name: /^移除$|^Remove$/i }));

    await waitFor(() => expect(h.identity.revalidate).toHaveBeenCalledTimes(1));
    await waitFor(() => {
      expect(screen.queryByTestId('team-skills-delete-error')).not.toBeInTheDocument();
    });
  });

  it('fetches SKILL.md only once when opening preview modal', async () => {
    renderPanel();
    fireEvent.click(await screen.findByText('team-brief'));
    await waitFor(() => expect(h.fetchTeamSkillContent).toHaveBeenCalledTimes(1));
    expect(h.fetchTeamSkillContent).toHaveBeenCalledWith('team-brief', 'SKILL.md');
  });

  it('closes open upload modal immediately when write permission is revoked', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/settings?tab=team-skills']}>
          <DaltonTeamSkillsPanel />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: /上传技能|Upload a skill/i }));
    expect(screen.getByTestId('team-skill-upload-zone')).toBeInTheDocument();

    h.identity = { ...h.identity, tier: 'internal', isAdmin: false };
    rerender(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/settings?tab=team-skills']}>
          <DaltonTeamSkillsPanel />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => {
      expect(screen.queryByTestId('team-skill-upload-zone')).not.toBeInTheDocument();
    });
  });

  it('uses compact empty state without a 0 count when no team skills exist', async () => {
    h.fetchTeamSkills.mockResolvedValue({ ...BASE_LIST, team_skills: [] });
    renderPanel();
    expect(await screen.findByText(/还没有团队安装的技能|No team skills installed yet/i)).toBeInTheDocument();
    expect(screen.queryByText('0')).not.toBeInTheDocument();
  });
});
