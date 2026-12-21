import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { SegmentedControl } from '@/components/ui/segmented-control';
import { SegmentedRow } from '@/pages/Settings/components/SettingsLayout';

describe('SegmentedControl mobile touch height', () => {
  it('adds narrow-screen min-h-9 on default and compact options without overriding desktop height', () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <SegmentedControl
        label="Mode"
        value="a"
        onChange={onChange}
        options={[
          { value: 'a', label: 'Alpha' },
          { value: 'b', label: 'Beta' },
        ]}
      />,
    );

    for (const btn of screen.getAllByRole('button')) {
      expect(btn).toHaveClass('max-md:min-h-9');
      expect(btn.className).not.toMatch(/(?:^|\s)md:min-h-/);
    }

    rerender(
      <SegmentedControl
        label="Mode"
        size="compact"
        value="a"
        onChange={onChange}
        options={[
          { value: 'a', label: 'Alpha' },
          { value: 'b', label: 'Beta' },
        ]}
      />,
    );

    for (const btn of screen.getAllByRole('button')) {
      expect(btn).toHaveClass('max-md:min-h-9');
    }

    rerender(
      <SegmentedRow
        label="Theme"
        value="a"
        onChange={onChange}
        options={[
          { value: 'a', label: 'Light' },
          { value: 'b', label: 'Dark' },
        ]}
      />,
    );

    for (const btn of screen.getAllByRole('button')) {
      expect(btn).toHaveClass('max-md:min-h-9');
    }
  });
});
