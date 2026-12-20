import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import { buildSeriesCatalog } from '@/lib/antigravitySeries';
import type { AntigravitySeriesEntry } from '@/api/model';

const NEON_SERIES: AntigravitySeriesEntry = {
  series_id: 'gemini-4-neon',
  series_prefix: 'gemini-4-neon',
  provider: 'antigravity-oauth',
  display_name: 'Gemini 4 Neon',
  qualified_display_name: 'Gemini 4 Neon',
  default_effort: 'high',
  default_model: 'gemini-4-neon-high-oauth',
  efforts: ['low', 'high'],
  variants: {
    low: 'gemini-4-neon-low-oauth',
    high: 'gemini-4-neon-high-oauth',
  },
};

const mocks = vi.hoisted(() => ({
  antigravityModels: ['gemini-4-neon-low-oauth', 'gemini-4-neon-high-oauth'],
}));

vi.mock('../../../utils/api', () => ({
  getHandoffLiveness: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts?.effort ? `${key}:${String(opts.effort)}` : key,
  }),
  Trans: ({ i18nKey }: { i18nKey: string }) => i18nKey,
}));

vi.mock('@/hooks/useAllModels', () => ({
  useAllModels: () => {
    const metadata: Record<string, { provider: string; display_name: string; reasoning_efforts: string[] }> = {
      'deepseek-flash': { provider: 'deepseek', display_name: 'DeepSeek Flash', reasoning_efforts: ['low', 'high'] },
    };
    if (mocks.antigravityModels.includes('gemini-4-neon-low-oauth')) {
      metadata['gemini-4-neon-low-oauth'] = {
        provider: 'antigravity-oauth',
        display_name: 'Gemini 4 Neon · Low',
        reasoning_efforts: [],
      };
    }
    if (mocks.antigravityModels.includes('gemini-4-neon-high-oauth')) {
      metadata['gemini-4-neon-high-oauth'] = {
        provider: 'antigravity-oauth',
        display_name: 'Gemini 4 Neon · High',
        reasoning_efforts: [],
      };
    }
    const valid = new Set(['deepseek-flash', ...mocks.antigravityModels]);
    return {
      models: {
        deepseek: { models: ['deepseek-flash'] },
        'antigravity-oauth': { models: mocks.antigravityModels },
      },
      metadata,
      rawMetadata: metadata,
      keylessModels: new Set(),
      payers: {},
      validModelNames: valid,
      catalogModelNames: valid,
      customModels: [],
      seriesCatalog: buildSeriesCatalog([NEON_SERIES]),
      isLoading: false,
      systemDefaults: { default_model: 'deepseek-flash', background_model: '' },
    };
  },
}));

import { HandoffApproval } from '../HandoffApproval';

describe('HandoffApproval: Antigravity display & submission alignment', () => {
  beforeEach(() => {
    mocks.antigravityModels = ['gemini-4-neon-low-oauth', 'gemini-4-neon-high-oauth'];
  });

  it('clears conflicting proposal effort=high when opening on an explicit Antigravity Low variant and approving directly', () => {
    const onApprove = vi.fn();
    renderWithProviders(
      <HandoffApproval
        proposal={{
          status: 'pending',
          question: 'Analyze NVDA',
          report_back: true,
          model: 'gemini-4-neon-low-oauth',
          effort: 'high',
        }}
        onApprove={onApprove}
        onReject={vi.fn()}
      />,
    );

    const modelBtn = screen.getByRole('button', { name: /chat\.analystCard\.selectModel/ });
    expect(modelBtn.textContent).toContain('Gemini 4 Neon');
    expect(modelBtn.textContent).toContain('chat.modelSelector.effortLow');
    expect(modelBtn.textContent).not.toContain('chat.modelSelector.effortHigh');

    // Approve directly without opening or touching the picker.
    fireEvent.click(screen.getByRole('button', { name: 'chatView:chat.analystCard.handOff' }));

    expect(onApprove).toHaveBeenCalledOnce();
    expect(onApprove).toHaveBeenCalledWith({ report_back: true, effort: '' });
  });

  it('clears conflicting proposal effort=high when inheriting a thread Antigravity Low variant and approving directly', () => {
    const onApprove = vi.fn();
    renderWithProviders(
      <HandoffApproval
        proposal={{
          status: 'pending',
          question: 'Continue NVDA analysis',
          report_back: true,
          effort: 'high',
          destination: { model: 'gemini-4-neon-low-oauth', effort: null },
        }}
        onApprove={onApprove}
        onReject={vi.fn()}
      />,
    );

    const modelBtn = screen.getByRole('button', { name: /chat\.analystCard\.selectModel/ });
    expect(modelBtn.textContent).toContain('Gemini 4 Neon');
    expect(modelBtn.textContent).toContain('chat.modelSelector.effortLow');

    fireEvent.click(screen.getByRole('button', { name: 'chatView:chat.analystCard.handOff' }));

    expect(onApprove).toHaveBeenCalledOnce();
    expect(onApprove).toHaveBeenCalledWith({ report_back: true, effort: '' });
  });

  it('preserves proposal effort=high if the user switches from Antigravity to a standard model', () => {
    const onApprove = vi.fn();
    renderWithProviders(
      <HandoffApproval
        proposal={{
          status: 'pending',
          question: 'Analyze NVDA',
          report_back: true,
          model: 'gemini-4-neon-low-oauth',
          effort: 'high',
        }}
        onApprove={onApprove}
        onReject={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /chat\.analystCard\.selectModel/ }));
    fireEvent.click(screen.getByRole('button', { name: 'chatView:chat.analystCard.defaultModel' }));
    fireEvent.click(screen.getByRole('button', { name: 'chatView:chat.analystCard.handOff' }));

    expect(onApprove).toHaveBeenCalledOnce();
    expect(onApprove).toHaveBeenCalledWith({ report_back: true, model: '' });
  });

  it('renders a single remaining Antigravity tier as read-only (not a clickable radio option)', () => {
    mocks.antigravityModels = ['gemini-4-neon-low-oauth'];
    renderWithProviders(
      <HandoffApproval
        proposal={{
          status: 'pending',
          question: 'Analyze NVDA',
          report_back: true,
          model: 'gemini-4-neon-low-oauth',
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /chat\.analystCard\.selectModel/ }));
    expect(screen.queryAllByRole('menuitemradio')).toHaveLength(0);
  });
});
