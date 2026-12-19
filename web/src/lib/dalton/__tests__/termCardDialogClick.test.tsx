import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { TermCard } from '@/pages/ChatAgent/components/charts/TermCard';

describe('TermCard click', () => {
  it('answers a click on its body inside a focusable dialog', () => {
    const onClick = vi.fn();
    render(
      <div role="dialog" tabIndex={-1}>
        <TermCard title="Preset" onClick={onClick}>
          <p>body text</p>
          <a href="https://example.com">link</a>
        </TermCard>
      </div>,
    );
    fireEvent.click(screen.getByText('body text'));
    expect(onClick).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText('link'));
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});
