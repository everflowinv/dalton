import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import type { FeatureState } from '@/types/api';

const h = vi.hoisted(() => ({
  features: [] as FeatureState[],
  mutateAsync: vi.fn(async (_args: { key: string; enabled: boolean | null }) => [] as FeatureState[]),
}));

vi.mock('@/hooks/useFeatures', () => ({
  useFeatures: () => ({ data: h.features, isLoading: false }),
  useSetFeatureOverride: () => ({ mutateAsync: h.mutateAsync }),
}));

vi.mock('../../usePreferenceWrite', () => ({
  useSaveFailureToast: () => (p: Promise<unknown>) => p,
}));

import { DaltonFeatureToggles } from '../DaltonFeatureToggles';

const SWITCH_NAME = /wakeups|唤醒/i;

const wakeupsFeature = (overrides: Partial<FeatureState> = {}): FeatureState => ({
  key: 'wakeups',
  label: 'Wakeups',
  description: '',
  enabled: false,
  gate: 'opt_in',
  min_tier: null,
  user_override: null,
  set_by_organization: false,
  ...overrides,
});

describe('DaltonFeatureToggles', () => {
  beforeEach(() => {
    h.mutateAsync.mockReset();
    h.mutateAsync.mockResolvedValue([]);
    h.features = [wakeupsFeature()];
  });

  it('turns wakeups on through the per-user feature override', () => {
    renderWithProviders(<DaltonFeatureToggles />);
    const toggle = screen.getByRole('switch', { name: SWITCH_NAME });
    expect(toggle).toHaveAttribute('aria-checked', 'false');

    fireEvent.click(toggle);
    expect(h.mutateAsync).toHaveBeenCalledWith({ key: 'wakeups', enabled: true });
  });

  it.each([
    ['the feature is off for the deployment', []],
    ['the gate is not one the person sets', [wakeupsFeature({ gate: 'none', enabled: true })]],
    ['the organization set it', [wakeupsFeature({ set_by_organization: true })]],
  ])('stays hidden when %s', (_why, features) => {
    h.features = features;
    renderWithProviders(<DaltonFeatureToggles />);
    expect(screen.queryByRole('switch', { name: SWITCH_NAME })).toBeNull();
  });

  it('turns the scratchpad off through the per-user feature override', () => {
    h.features = [wakeupsFeature({ key: 'scratchpad', gate: 'opt_out', enabled: true })];
    renderWithProviders(<DaltonFeatureToggles />);
    const toggle = screen.getByRole('switch', { name: /scratchpad|草稿/i });
    expect(toggle).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(toggle);
    expect(h.mutateAsync).toHaveBeenCalledWith({ key: 'scratchpad', enabled: false });
  });
});
