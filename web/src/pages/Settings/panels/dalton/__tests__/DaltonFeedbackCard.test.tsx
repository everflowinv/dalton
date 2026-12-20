import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import { DaltonFeedbackCard } from '../DaltonFeedbackCard';
import { DaltonTeamOpsPanel } from '../DaltonTeamOpsPanel';
import type {
  DaltonFeedbackItem,
  DaltonFeedbackListResponse,
  DaltonFeedbackRating,
} from '@/pages/Settings/utils/daltonApi';

const h = vi.hoisted(() => ({
  callerTier: 'admin' as string | null,
  fetchFeedback: vi.fn<
    (params?: { rating?: DaltonFeedbackRating; limit?: number }) => Promise<DaltonFeedbackListResponse>
  >(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const tier = h.callerTier ?? 'unknown';
    const ready = tier === 'admin' || tier === 'internal' || tier === 'external';
    return {
      tier: ready ? tier : 'unknown',
      status: ready ? 'ready' : 'error',
      authMode: ready ? 'local' : null,
      isPlatform: false,
      isKnown: ready,
      isConfirming: false,
      isMultiUserAuth: ready,
      isSingleUserOss: false,
      isAdmin: ready && tier === 'admin',
      isInternal: ready && (tier === 'admin' || tier === 'internal'),
      isExternal: ready && tier === 'external',
      canActAsOwner: ready && (tier === 'admin' || tier === 'internal'),
      canPublishPublic: ready && tier === 'admin',
      canInvite: ready && (tier === 'admin' || tier === 'internal'),
      isTeamCredentialsShared: true,
      canManageCredentials: ready && tier === 'admin',
      isPm: ready && tier === 'admin',
      colleagueSharingEnabled: false,
      getLatestIdentity: () => ({ tier }),
      isConfirmingNow: () => false,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  const capabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: 'core',
      capabilities,
      hasCapability: () => false,
      capabilityState: () => 'off',
      status: 'ready',
      retry: () => {},
      brandName: 'LangAlpha',
      fingerprint: null,
      tickerLogosEnabled: false,
      marketEnabled: true,
      artifactCommentsEnabled: false,
      deliveryDismissSupported: false,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: true,
      isEverflowBuild: false,
    }),
  };
});

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/pages/ChatAgent/components/thumbDownCategories', () => ({
  ISSUE_CATEGORIES: [
    { value: 'Incorrect data or numbers', key: 'incorrectData' },
    { value: 'Outdated information', key: 'outdated' },
  ],
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonFeedback: (params?: { rating?: DaltonFeedbackRating; limit?: number }) =>
    h.fetchFeedback(params),
}));

function renderWithClient(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const LONG_COMMENT = '这是非常长的补充说明内容。'.repeat(15);

const THUMBS_DOWN_ITEM: DaltonFeedbackItem = {
  feedback_id: 'fb-down-1',
  created_at: '2026-12-20T10:30:00Z',
  member_display_name: 'Alice Lin',
  thread_id: 'thread-abc',
  thread_title: 'Q4 财报分析',
  thread_readable: true,
  turn_index: 3,
  rating: 'thumbs_down',
  issue_categories: ['Incorrect data or numbers', 'Custom legacy category'],
  comment: LONG_COMMENT,
  consent_human_review: true,
};

const THUMBS_UP_ITEM: DaltonFeedbackItem = {
  feedback_id: 'fb-up-1',
  created_at: '2026-12-19T08:00:00Z',
  member_display_name: 'Bob Chen',
  thread_id: 'thread-xyz',
  thread_title: '行业周报草稿',
  thread_readable: true,
  turn_index: 1,
  rating: 'thumbs_up',
  issue_categories: [],
  comment: '分析很清晰',
  consent_human_review: false,
};

describe('DaltonFeedbackCard', () => {
  beforeEach(() => {
    h.callerTier = 'admin';
    h.fetchFeedback.mockReset();
  });

  afterEach(async () => {
    await i18n.changeLanguage('en-US');
  });

  it('renders a thumbs-down feedback row by default with thread link, localized category label via dynamic import, review badge, wrapping classes, and collapsible comment', async () => {
    await i18n.changeLanguage('zh-CN');
    h.fetchFeedback.mockResolvedValueOnce({ items: [THUMBS_DOWN_ITEM] });

    renderWithClient(<DaltonFeedbackCard />);

    expect(await screen.findByTestId('dalton-feedback-row-fb-down-1')).toBeInTheDocument();
    expect(h.fetchFeedback).toHaveBeenCalledWith({ rating: 'thumbs_down' });

    const threadLink = screen.getByTestId('dalton-feedback-thread-link-fb-down-1');
    expect(threadLink).toHaveAttribute('href', '/chat/t/thread-abc');
    expect(threadLink).toHaveTextContent('Q4 财报分析');
    expect(threadLink).toHaveClass('min-w-0', '[overflow-wrap:anywhere]');

    const memberEl = screen.getByText('Alice Lin');
    expect(memberEl).toHaveClass('min-w-0', '[overflow-wrap:anywhere]');
    expect(screen.getByText('第 3 轮')).toBeInTheDocument();
    expect(await screen.findByText('数据或数字错误')).toBeInTheDocument();
    expect(screen.getByText('数据或数字错误')).toHaveClass('[overflow-wrap:anywhere]');
    expect(screen.getByText('Custom legacy category')).toBeInTheDocument();
    expect(screen.getByTestId('dalton-feedback-review-badge-fb-down-1')).toHaveTextContent(
      '申请人工审核',
    );

    const toggleBtn = screen.getByTestId('dalton-feedback-toggle-comment-fb-down-1');
    expect(toggleBtn).toHaveTextContent('展开说明');
    expect(screen.queryByTestId('dalton-feedback-full-comment-fb-down-1')).not.toBeInTheDocument();

    fireEvent.click(toggleBtn);
    expect(await screen.findByTestId('dalton-feedback-full-comment-fb-down-1')).toHaveTextContent(
      LONG_COMMENT,
    );
    expect(toggleBtn).toHaveTextContent('收起说明');
  });

  it('renders unreadable thread placeholder without a link when thread_readable is false', async () => {
    await i18n.changeLanguage('zh-CN');
    h.fetchFeedback.mockResolvedValueOnce({
      items: [
        {
          ...THUMBS_DOWN_ITEM,
          feedback_id: 'fb-unreadable',
          thread_title: null,
          thread_readable: false,
        },
      ],
    });

    renderWithClient(<DaltonFeedbackCard />);

    const placeholder = await screen.findByTestId('dalton-feedback-thread-unreadable-fb-unreadable');
    expect(placeholder).toHaveTextContent('无权查看的对话');
    expect(placeholder).toHaveClass('min-w-0', '[overflow-wrap:anywhere]');
    expect(screen.queryByTestId('dalton-feedback-thread-link-fb-unreadable')).not.toBeInTheDocument();
    expect(placeholder.closest('a')).toBeNull();
  });

  it('switches filter from thumbs down to all and refetches without rating filter', async () => {
    h.fetchFeedback
      .mockResolvedValueOnce({ items: [THUMBS_DOWN_ITEM] })
      .mockResolvedValueOnce({ items: [THUMBS_DOWN_ITEM, THUMBS_UP_ITEM] });

    renderWithClient(<DaltonFeedbackCard />);
    expect(await screen.findByTestId('dalton-feedback-row-fb-down-1')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-feedback-filter-all'));

    await waitFor(() => {
      expect(h.fetchFeedback).toHaveBeenLastCalledWith(undefined);
    });
    expect(await screen.findByTestId('dalton-feedback-row-fb-up-1')).toBeInTheDocument();
    expect(screen.getByText('Bob Chen')).toBeInTheDocument();
    expect(screen.getByText('分析很清晰')).toBeInTheDocument();
  });

  it('shows filter-specific empty states for thumbs down and all', async () => {
    h.fetchFeedback
      .mockResolvedValueOnce({ items: [] })
      .mockResolvedValueOnce({ items: [] });

    renderWithClient(<DaltonFeedbackCard />);

    expect(await screen.findByText('No thumbs-down feedback yet.')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-feedback-filter-all'));
    expect(await screen.findByText('No feedback yet.')).toBeInTheDocument();
  });

  it('does not render in DaltonTeamOpsPanel for non-admin members and renders for admins', async () => {
    h.fetchFeedback.mockResolvedValue({ items: [] });

    h.callerTier = 'internal';
    const { rerender } = renderWithClient(<DaltonTeamOpsPanel />);
    expect(screen.queryByTestId('dalton-feedback-card')).not.toBeInTheDocument();
    expect(h.fetchFeedback).not.toHaveBeenCalled();

    h.callerTier = 'admin';
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <DaltonTeamOpsPanel />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId('dalton-feedback-card')).toBeInTheDocument();
  });
});
