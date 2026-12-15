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
import { StorageTab } from '@/pages/ChatAgent/components/sandbox/StorageTab';
import { ToolsTab } from '@/pages/ChatAgent/components/sandbox/ToolsTab';
import { PackagesTab } from '@/pages/ChatAgent/components/sandbox/PackagesTab';
import type { SandboxStats } from '@/pages/ChatAgent/components/sandbox/sandboxTypes';

const statsFixture: SandboxStats = {
  sandbox_id: 'sbx-1',
  state: 'running',
  provider: 'daytona',
  resources: { cpu: 2, memory: 4, disk: 20, gpu: 0 },
  disk_usage: { used: '1.2G', available: '18.8G', total: '20G', use_percent: '6%' },
  directory_breakdown: [{ path: 'results', size: '12M' }],
  mcp_servers: [],
  skills: [],
  packages: [],
  default_packages: [],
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

  it('B-18: localizes StorageTab, ToolsTab, and PackagesTab in zh-CN', async () => {
    await i18n.changeLanguage('zh-CN');

    const { rerender } = render(
      <ToolsTab stats={statsFixture} refreshing={false} refreshResult={null} onRefresh={vi.fn()} />,
    );
    expect(screen.getByText(filePanelZh.sandboxSettings.tools.connectedMcp)).toBeInTheDocument();
    expect(screen.getByText(filePanelZh.sandboxSettings.tools.noMcp)).toBeInTheDocument();
    expect(screen.getByText(filePanelZh.sandboxSettings.tools.syncButton)).toBeInTheDocument();

    rerender(
      <StorageTab stats={statsFixture} showDirBreakdown={false} onToggleBreakdown={vi.fn()} />,
    );
    expect(screen.getByText('已用 1.2G')).toBeInTheDocument();
    expect(screen.getByText('可用 18.8G')).toBeInTheDocument();
    expect(screen.getByText('明细（1 个目录）')).toBeInTheDocument();

    rerender(
      <PackagesTab workspaceId="ws-1" packages={[]} defaultPackages={[]} onInstalled={vi.fn()} />,
    );
    expect(screen.getByPlaceholderText(filePanelZh.sandboxSettings.packages.filterPlaceholder)).toBeInTheDocument();
    expect(screen.getByText(filePanelZh.sandboxSettings.packages.noneInstalled)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: filePanelZh.sandboxSettings.packages.install })).toBeInTheDocument();
  });
});
