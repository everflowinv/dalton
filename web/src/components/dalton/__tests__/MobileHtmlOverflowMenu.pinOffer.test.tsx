import { useState } from 'react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import type { usePinPageAsDashboard } from '@/lib/dashboards';
import type { HeaderActionFlags, MobileHtmlTools } from '@/pages/ChatAgent/components/FileHeaderActions';
import { WorkspaceProvider } from '@/pages/ChatAgent/contexts/WorkspaceContext';
import { MobileHtmlOverflowMenu } from '../MobileHtmlOverflowMenu';
import { makeMinimalCommentUi } from './mobileMenuTestKit';

type PinPageArgs = Parameters<typeof usePinPageAsDashboard>;
type PinPageResult = ReturnType<typeof usePinPageAsDashboard>;

const pinMock = vi.hoisted(() => ({
  calls: [] as Array<{
    path: PinPageArgs[0];
    origin: PinPageArgs[1];
    root: PinPageArgs[2];
  }>,
  submitCount: 0,
  resolveDeferred: null as (() => void) | null,
}));

vi.mock('virtual:packs/filePanel', async () => {
  const { PinPageMenuOffer } = await import('@/packs/finance/dalton/PinPageMenuOffer');
  return {
    default: [
      {
        pack: 'finance',
        part: {
          tabs: {},
          bodies: {},
          pageActions: [{ key: 'dashboard', Action: () => null, MenuOffer: PinPageMenuOffer }],
        },
      },
    ],
  };
});

vi.mock('@/hooks/useServerPacks', () => ({
  useServerPacks: () => new Set(['finance']),
}));

vi.mock('@/lib/dashboards', () => ({
  usePinPageAsDashboard: (
    path: PinPageArgs[0],
    origin: PinPageArgs[1],
    root?: PinPageArgs[2],
  ): PinPageResult => {
    pinMock.calls.push({ path, origin, root });
    const [pending, setPending] = useState(false);
    const [pinned, setPinned] = useState(false);
    const pinIt = () => {
      if (pending) return;
      pinMock.submitCount += 1;
      setPending(true);
      const deferred = new Promise<void>((resolve) => {
        pinMock.resolveDeferred = resolve;
      });
      void deferred.then(() => {
        setPending(false);
        setPinned(true);
      });
    };
    return { pinned, pending, pinIt };
  },
}));

vi.mock('@/hooks/useArtifact', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useArtifact')>();
  return {
    ...actual,
    useArtifactRecord: () => ({ data: null }),
    useArtifactComments: () => ({ data: [] }),
    useArtifactDestinations: () => ({ data: undefined }),
    sharedSeq: () => null,
  };
});

const BASE_ACTIONS: HeaderActionFlags = {
  showToggleHtmlSource: false,
  showUnshareOnly: false,
  showPublish: false,
  showOwnerArtifactMenu: false,
  showOpenUrl: false,
  showDownload: false,
  showEdit: false,
  showCommentTools: true,
  showPinDashboard: true,
  showArtifactCrumbs: false,
};

const TEST_MOBILE_HTML_TOOLS: MobileHtmlTools = {
  tabId: 'tab-1',
  ui: makeMinimalCommentUi(),
  threadId: 'thread-1',
  versionView: null,
  modeDisabled: false,
  readAt: null,
};

function renderMenu(isPendingHtmlDoc = false) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <WorkspaceProvider
          workspaceId="ws-1"
          downloadFile={null}
          folders={{ rootDir: '/ws/root', siblings: [] }}
        >
          <MobileHtmlOverflowMenu
            workspaceId="ws-1"
            selectedFile="reports/q3.html"
            linkedDocPath={null}
            isPendingHtmlDoc={isPendingHtmlDoc}
            onOpenDocAsTab={null}
            access={{ kind: 'owner' }}
            actions={BASE_ACTIONS}
            openPublish={null}
            openUnshareOnly={null}
            htmlSource={false}
            onToggleHtmlSource={null}
            openUrl={null}
            onStartEdit={vi.fn()}
            download={vi.fn()}
            downloadPending={false}
            onExportHtmlPdf={vi.fn()}
            pdfBranding={false}
            onTogglePdfBranding={vi.fn()}
            pdfPageNumbers={false}
            onTogglePdfPageNumbers={vi.fn()}
            pdfScale={1}
            onSelectPdfScale={vi.fn()}
            mobileHtmlTools={TEST_MOBILE_HTML_TOOLS}
          />
        </WorkspaceProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('MobileHtmlOverflowMenu page menu offer', () => {
  beforeEach(() => {
    pinMock.calls.length = 0;
    pinMock.submitCount = 0;
    pinMock.resolveDeferred = null;
  });

  it('forwards root and threadId, submits once, and stays disabled across close and reopen while pending', async () => {
    const user = userEvent.setup();
    renderMenu(false);

    // Mounted outside DropdownMenuContent before the menu opens, with full (path, origin, root) args.
    expect(pinMock.calls[0]).toEqual({
      path: 'reports/q3.html',
      origin: { workspaceId: 'ws-1', threadId: 'thread-1' },
      root: '/ws/root',
    });

    await user.click(screen.getByTestId('file-header-mobile-more'));
    const firstItem = await screen.findByTestId('file-header-mobile-pin-dashboard');
    expect(firstItem).not.toHaveAttribute('aria-disabled', 'true');
    await user.click(firstItem);
    expect(pinMock.submitCount).toBe(1);

    // Reopen while the first request is still unresolved: pending state survives close/reopen.
    await user.click(screen.getByTestId('file-header-mobile-more'));
    const reopenedItem = await screen.findByTestId('file-header-mobile-pin-dashboard');
    expect(reopenedItem).toHaveAttribute('aria-disabled', 'true');
    await user.click(reopenedItem);
    expect(pinMock.submitCount).toBe(1);

    await act(async () => {
      pinMock.resolveDeferred?.();
    });
    await waitFor(() => {
      expect(screen.getByTestId('file-header-mobile-pin-dashboard')).not.toHaveAttribute('aria-disabled', 'true');
    });
  });

  it('disables the pin menu item when the framed HTML document is pending', async () => {
    const user = userEvent.setup();
    renderMenu(true);

    await user.click(screen.getByTestId('file-header-mobile-more'));
    const item = await screen.findByTestId('file-header-mobile-pin-dashboard');
    expect(item).toHaveAttribute('aria-disabled', 'true');
  });
});
