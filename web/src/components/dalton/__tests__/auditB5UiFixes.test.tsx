import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import i18n from 'i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryKeys } from '@/lib/queryKeys';
import filePanelEn from '@/locales/filePanel/en-US.json';
import filePanelZh from '@/locales/filePanel/zh-CN.json';
import { threadFileScenes } from '@/pages/Onboarding/engine/introScenes/threadFiles';
import { FrozenSceneTime, SceneClock } from '@/pages/Onboarding/engine/introScenes/clock';
import zhMain from '@/locales/zh-CN.json';
import { PackageManager, RefreshTools, WorkspaceStats } from '@/pages/ChatAgent/components/WorkspaceControls';
import type { getSandboxStats } from '@/pages/ChatAgent/utils/api/sandbox';

const statsFixture: Awaited<ReturnType<typeof getSandboxStats>> = {
  provider: 'daytona',
  disk_usage: { used: '1.2G', available: '18.8G', total: '20G' },
  directory_breakdown: [{ path: 'results', size: '12M' }],
  mcp_servers: [],
  skills: [],
  packages: [],
};

describe('Audit B-5 UI fixes (B-14, B-18)', () => {
  const prevLang = i18n.language;

  beforeEach(async () => {
    if (!i18n.hasResourceBundle('zh-CN', 'filePanel')) {
      i18n.addResourceBundle('zh-CN', 'filePanel', filePanelZh, true, true);
    }
    if (!i18n.hasResourceBundle('en-US', 'filePanel')) {
      i18n.addResourceBundle('en-US', 'filePanel', filePanelEn, true, true);
    }
    await i18n.changeLanguage('en-US');
  });

  afterEach(async () => {
    await i18n.changeLanguage(prevLang || 'en-US');
    vi.restoreAllMocks();
  });

  it('B-14: hides Drive row in onboarding filePanel scene when drive feature is off and shows it when on', () => {
    const FilePanelScene = threadFileScenes.filePanel.Scene;

    const offClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    offClient.setQueryData(queryKeys.features.list(), {
      features: [{ key: 'drive', enabled: false }],
    });
    const offRender = render(
      <QueryClientProvider client={offClient}>
        <FrozenSceneTime.Provider value={0}>
          <SceneClock length={threadFileScenes.filePanel.length}>
            <FilePanelScene />
          </SceneClock>
        </FrozenSceneTime.Provider>
      </QueryClientProvider>,
    );
    expect(screen.queryByText(filePanelEn.tabs.drive)).not.toBeInTheDocument();
    expect(screen.getByText(filePanelEn.tabs.memory)).toBeInTheDocument();
    expect(offRender.container.querySelector('.lucide-hard-drive')).toBeNull();
    offRender.unmount();

    const onClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    onClient.setQueryData(queryKeys.features.list(), {
      features: [{ key: 'drive', enabled: true }],
    });
    const onRender = render(
      <QueryClientProvider client={onClient}>
        <FrozenSceneTime.Provider value={0}>
          <SceneClock length={threadFileScenes.filePanel.length}>
            <FilePanelScene />
          </SceneClock>
        </FrozenSceneTime.Provider>
      </QueryClientProvider>,
    );
    expect(screen.getByText(filePanelEn.tabs.drive)).toBeInTheDocument();
    expect(onRender.container.querySelectorAll('.lucide-hard-drive').length).toBe(2);
  });

  it('B-18: localizes WorkspaceControls (RefreshTools, WorkspaceStats, PackageManager) in zh-CN', async () => {
    await i18n.changeLanguage('zh-CN');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.computers.workspaceStats('comp-1', 'ws-1'), statsFixture);

    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <RefreshTools id="comp-1" workspaceId="ws-1" />
      </QueryClientProvider>,
    );
    expect(screen.getByRole('button', { name: zhMain.computer.options.refreshTools })).toBeInTheDocument();

    rerender(
      <QueryClientProvider client={qc}>
        <WorkspaceStats id="comp-1" workspaceId="ws-1" />
      </QueryClientProvider>,
    );
    expect(screen.getByText(zhMain.computer.options.usage)).toBeInTheDocument();
    expect(screen.getByText(zhMain.computer.options.freeSpace)).toBeInTheDocument();
    expect(screen.getByText('18.8G')).toBeInTheDocument();

    rerender(
      <QueryClientProvider client={qc}>
        <PackageManager id="comp-1" workspaceId="ws-1" />
      </QueryClientProvider>,
    );
    expect(screen.getByText(zhMain.computer.options.installHeading)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(zhMain.computer.options.filterPackages)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: zhMain.computer.options.installAction })).toBeInTheDocument();
  });
});
