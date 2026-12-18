import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import {
  applyPreviewTextSize,
  getPreviewTextSize,
  PREVIEW_TEXT_SIZE_SPECS,
  setPreviewTextSize,
  type PreviewTextSize,
} from '../previewTextSize';
import { DaltonPreviewTextSizeRow } from '@/pages/Settings/panels/dalton/DaltonPreviewTextSizeRow';
import { SETTINGS } from '@/pages/Settings/sections';
import { MarkdownFile } from '@/pages/ChatAgent/components/viewers/comments/markdown/MarkdownFile';

vi.mock('@/pages/ChatAgent/components/Markdown', () => ({
  default: ({ content, className }: { content: string; className?: string }) => (
    <div className={`markdown-root ${className ?? ''}`}>{content}</div>
  ),
}));

function resetPreviewTextSizeState() {
  localStorage.removeItem('previewTextSize');
  document.documentElement.style.removeProperty('--preview-font-size');
  document.documentElement.style.removeProperty('--preview-line-height');
}

describe('previewTextSize storage and CSS variables', () => {
  beforeEach(resetPreviewTextSizeState);
  afterEach(() => {
    cleanup();
    resetPreviewTextSizeState();
  });

  it('defaults to standard when localStorage has no value', () => {
    expect(getPreviewTextSize()).toBe('standard');
  });

  it('persists and reads back each valid tier from localStorage', () => {
    for (const tier of ['standard', 'large', 'larger'] as const) {
      setPreviewTextSize(tier);
      expect(localStorage.getItem('previewTextSize')).toBe(tier);
      expect(getPreviewTextSize()).toBe(tier);
    }
  });

  it('falls back to standard when localStorage holds an invalid value', () => {
    for (const invalid of ['', 'huge', '1.1', 'MEDIUM', 'null']) {
      localStorage.setItem('previewTextSize', invalid);
      expect(getPreviewTextSize()).toBe('standard');
    }
  });

  it('updates root CSS variables immediately when setting each tier', () => {
    for (const tier of ['large', 'larger', 'standard'] as const) {
      setPreviewTextSize(tier);
      expect(document.documentElement.style.getPropertyValue('--preview-font-size')).toBe(
        PREVIEW_TEXT_SIZE_SPECS[tier].fontSize,
      );
      expect(document.documentElement.style.getPropertyValue('--preview-line-height')).toBe(
        PREVIEW_TEXT_SIZE_SPECS[tier].lineHeight,
      );
    }
  });

  it('normalizes an invalid runtime value passed to setPreviewTextSize back to standard', () => {
    setPreviewTextSize('large');
    setPreviewTextSize('bogus' as PreviewTextSize);
    expect(localStorage.getItem('previewTextSize')).toBe('standard');
    expect(document.documentElement.style.getPropertyValue('--preview-font-size')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.standard.fontSize,
    );
    expect(document.documentElement.style.getPropertyValue('--preview-line-height')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.standard.lineHeight,
    );
  });

  it('applies the saved value from localStorage on demand without rewriting storage', () => {
    localStorage.setItem('previewTextSize', 'larger');
    applyPreviewTextSize();
    expect(document.documentElement.style.getPropertyValue('--preview-font-size')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.larger.fontSize,
    );
    expect(document.documentElement.style.getPropertyValue('--preview-line-height')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.larger.lineHeight,
    );
    expect(localStorage.getItem('previewTextSize')).toBe('larger');
  });

  it('uses a unitless line-height ratio for standard matching text-sm', () => {
    expect(PREVIEW_TEXT_SIZE_SPECS.standard.fontSize).toBe('0.875rem');
    expect(PREVIEW_TEXT_SIZE_SPECS.standard.lineHeight).toBe('calc(1.25 / 0.875)');
  });

  it('registers previewTextSize in SETTINGS search metadata under general', () => {
    expect(SETTINGS.previewTextSize).toMatchObject({
      section: 'general',
      anchor: 'preview-text-size',
      labelKey: 'settings:dalton.previewTextSize',
      descKey: 'settings:dalton.previewTextSizeDesc',
    });
    expect(SETTINGS.previewTextSize.keywords).toContain('预览');
    expect(SETTINGS.previewTextSize.keywords).toContain('字号');
    expect(SETTINGS.previewTextSize.keywords).toContain('行距');
    expect(SETTINGS.previewTextSize.keywords).toContain('preview');
    expect(SETTINGS.previewTextSize.keywords).toContain('text size');
  });

  it('updates root variables and localStorage when picking a tier in Settings', () => {
    localStorage.setItem('previewTextSize', 'large');
    const { container } = renderWithProviders(<DaltonPreviewTextSizeRow />);
    expect(container.querySelector('#preview-text-size')).not.toBeNull();

    const largeBtn = screen.getByRole('button', { name: /^(Large|较大)$/ });
    const largerBtn = screen.getByRole('button', { name: /^(Larger|大)$/ });
    const standardBtn = screen.getByRole('button', { name: /^(Standard|标准)$/ });

    expect(largeBtn).toHaveAttribute('aria-pressed', 'true');
    expect(largerBtn).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(largerBtn);
    expect(largerBtn).toHaveAttribute('aria-pressed', 'true');
    expect(localStorage.getItem('previewTextSize')).toBe('larger');
    expect(document.documentElement.style.getPropertyValue('--preview-font-size')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.larger.fontSize,
    );
    expect(document.documentElement.style.getPropertyValue('--preview-line-height')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.larger.lineHeight,
    );

    fireEvent.click(standardBtn);
    expect(standardBtn).toHaveAttribute('aria-pressed', 'true');
    expect(localStorage.getItem('previewTextSize')).toBe('standard');
    expect(document.documentElement.style.getPropertyValue('--preview-font-size')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.standard.fontSize,
    );
  });

  it('adds the Dalton preview class and applies saved variables when MarkdownFile mounts', () => {
    localStorage.setItem('previewTextSize', 'large');
    const { container } = renderWithProviders(
      <MarkdownFile content="# Hello" comments={null} />,
    );

    const previewRoot = container.querySelector('.markdown-print-content.dalton-markdown-preview');
    expect(previewRoot).not.toBeNull();
    expect(document.documentElement.style.getPropertyValue('--preview-font-size')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.large.fontSize,
    );
    expect(document.documentElement.style.getPropertyValue('--preview-line-height')).toBe(
      PREVIEW_TEXT_SIZE_SPECS.large.lineHeight,
    );
  });
});
