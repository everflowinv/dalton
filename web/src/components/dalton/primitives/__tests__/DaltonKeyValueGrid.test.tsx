import { afterEach, describe, expect, it } from 'vitest';
import '@testing-library/jest-dom';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { Disclosure } from '@/components/ui/Disclosure';
import { DaltonItemRow, DaltonKeyValueGrid } from '../DaltonKeyValueList';
import { DaltonNavButton, DaltonRefreshButton } from '../DaltonSettingsCard';

// The real Settings.css divider rule: every child of a card after the first gets a top border.
const DIVIDER_RULE = '.settings-card > * + * { border-top: 1px solid rgb(200, 200, 200); }';

afterEach(() => {
  document.head.querySelectorAll('style[data-test-divider]').forEach((el) => el.remove());
});

describe('DaltonKeyValueGrid', () => {
  it('draws no divider above grid cells after the first', () => {
    const style = document.createElement('style');
    style.setAttribute('data-test-divider', '');
    style.textContent = DIVIDER_RULE;
    document.head.appendChild(style);
    render(
      <DaltonKeyValueGrid
        columns={2}
        items={[
          { testId: 'cell-a', label: 'A', value: '1' },
          { testId: 'cell-b', label: 'B', value: '2' },
        ]}
      />,
    );
    expect(getComputedStyle(screen.getByTestId('cell-b')).borderTopStyle).not.toBe('solid');
  });

  it('collapses 4-column grids to a single column below sm', () => {
    const { container } = render(
      <DaltonKeyValueGrid
        columns={4}
        items={[
          { testId: 'cell-1', label: 'A', value: '1' },
          { testId: 'cell-2', label: 'B', value: '2' },
          { testId: 'cell-3', label: 'C', value: '3' },
          { testId: 'cell-4', label: 'D', value: '4' },
        ]}
      />,
    );
    const grid = container.firstElementChild as HTMLElement;
    expect(grid.className).toContain('grid-cols-1');
    expect(grid.className).toContain('sm:grid-cols-4');
    expect(grid.className).not.toContain('grid-cols-2');
  });
});

describe('DaltonItemRow', () => {
  it('omits the detail divider box when conditional children evaluate to falsy nodes', () => {
    const showA = false;
    const showB = false;
    render(
      <DaltonItemRow testId="empty-row" title="Row">
        {showA && <span>A</span>}
        {showB && <span>B</span>}
        {null}
        {undefined}
      </DaltonItemRow>,
    );
    const row = screen.getByTestId('empty-row');
    expect(row.children).toHaveLength(1);
    expect(row.querySelector('.border-t')).toBeNull();
  });

  it('moves the solid divider into Disclosure so collapsed disclosures leave no visible empty border box', () => {
    const { rerender } = render(
      <DaltonItemRow testId="disclosure-row" title="Row">
        <Disclosure open={false}>
          <div data-testid="disclosure-body">Details</div>
        </Disclosure>
      </DaltonItemRow>,
    );
    const row = screen.getByTestId('disclosure-row');
    const disclosureOuter = row.children[1] as HTMLElement;
    expect(disclosureOuter).toHaveAttribute('hidden');
    expect(disclosureOuter.classList).not.toContain('border-t');
    const inner = disclosureOuter.firstElementChild as HTMLElement;
    expect(inner.classList).toContain('border-t');
    expect(inner.className).toContain('px-[18px]');
    expect(inner.className).not.toContain('rule-t');
    expect(screen.queryByTestId('disclosure-body')).toBeNull();

    rerender(
      <DaltonItemRow testId="disclosure-row" title="Row">
        <Disclosure open={true}>
          <div data-testid="disclosure-body">Details</div>
        </Disclosure>
      </DaltonItemRow>,
    );
    expect(disclosureOuter).not.toHaveAttribute('hidden');
    expect(screen.getByTestId('disclosure-body')).toBeInTheDocument();
  });

  it('keeps a stable key on the plain detail container when sibling notices appear', () => {
    const showNotice = false;
    const { rerender } = render(
      <DaltonItemRow testId="stable-row" title="Row">
        <input data-testid="rename-input" defaultValue="alpha" />
        {showNotice && <div data-testid="test-notice">ok</div>}
      </DaltonItemRow>,
    );
    const inputBefore = screen.getByTestId('rename-input');
    inputBefore.focus();
    expect(document.activeElement).toBe(inputBefore);

    rerender(
      <DaltonItemRow testId="stable-row" title="Row">
        <input data-testid="rename-input" defaultValue="alpha" />
        <div data-testid="test-notice">ok</div>
      </DaltonItemRow>,
    );
    expect(screen.getByTestId('rename-input')).toBe(inputBefore);
    expect(document.activeElement).toBe(inputBefore);
    expect(screen.getByTestId('test-notice')).toBeInTheDocument();
  });

  it('draws only one top divider when plain children and an open Disclosure render together', () => {
    render(
      <DaltonItemRow testId="mixed-row" title="Row">
        <div data-testid="probe-notice">ok</div>
        <Disclosure open={true}>
          <div data-testid="disclosure-body">Details</div>
        </Disclosure>
      </DaltonItemRow>,
    );
    const row = screen.getByTestId('mixed-row');
    expect(row.querySelectorAll('.border-t')).toHaveLength(1);
    expect(screen.getByTestId('probe-notice')).toBeInTheDocument();
    expect(screen.getByTestId('disclosure-body')).toBeInTheDocument();
  });
});

describe('DaltonNavButton & DaltonRefreshButton', () => {
  it('renders DaltonNavButton with standard Button styling classes instead of a bare button', () => {
    render(
      <MemoryRouter>
        <DaltonNavButton to="/automations" label="Automations" testId="nav-btn" />
      </MemoryRouter>,
    );
    const btn = screen.getByTestId('nav-btn');
    expect(btn).toHaveAttribute('data-slot', 'button');
    expect(btn).toHaveAttribute('data-variant', 'outline');
    expect(btn.className).toContain('inline-flex');
    expect(btn.className).toContain('border');
    expect(btn.className).toContain('rounded-md');
    expect(btn.className).toContain('tap-target');
    expect(btn.className).toContain('h-8');
  });

  it('marks DaltonRefreshButton icon shrink-0 so narrow headers cannot compress it', () => {
    render(<DaltonRefreshButton onClick={() => {}} label="Refresh" testId="refresh-btn" />);
    const icon = screen.getByTestId('refresh-btn').querySelector('svg');
    expect(icon).not.toBeNull();
    expect(icon?.getAttribute('class')).toContain('shrink-0');
  });
});
