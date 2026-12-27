import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, expect, it } from 'vitest';
import { queryKeys } from '@/lib/queryKeys';
import { ListingText } from '../ListingText';
import { WatchingText } from '../WatchingText';

function show(node: React.ReactElement) {
  const client = new QueryClient();
  const view = render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
  return { client, view };
}

describe('ListingText', () => {
  it('prints a lettered symbol as it is, with no query client needed', () => {
    render(<ListingText symbol="AAPL" name="Apple Inc." />);
    expect(screen.getByText('AAPL')).toBeInTheDocument();
  });

  it('leads with the name once the quote its list keeps brings one', async () => {
    const { client, view } = show(<ListingText symbol="600519.SH" />);
    expect(view.container.textContent).toBe('600519.SH');
    client.setQueryData(queryKeys.quote.detail('600519.SH'), { symbol: '600519.SH', name_local: '贵州茅台' });
    expect(await screen.findByTitle('贵州茅台 600519.SH')).toBeInTheDocument();
    expect(view.container.textContent).toBe('贵州茅台600519.SH');
  });

  it('prints the name with its exchange suffix where room is short, keeping the symbol in title', () => {
    const { view } = show(<ListingText symbol="7203.T" name="Toyota Motor Corporation" nameOnly />);
    expect(view.container.textContent).toBe('Toyota MotorT');
    expect(screen.getByTitle('Toyota Motor 7203.T')).toBeInTheDocument();
  });

  it('distinguishes same-name A/H listings in nameOnly mode by exchange suffix', () => {
    show(
      <div>
        <span data-testid="row-a"><ListingText symbol="601318.SH" name="中国平安" nameOnly /></span>
        <span data-testid="row-h"><ListingText symbol="2318.HK" name="中国平安" nameOnly /></span>
      </div>,
    );
    expect(screen.getByTestId('row-a').textContent).toBe('中国平安SH');
    expect(screen.getByTestId('row-h').textContent).toBe('中国平安HK');
    expect(screen.getByTestId('row-a').textContent).not.toBe(screen.getByTestId('row-h').textContent);
    expect(screen.getByTitle('中国平安 601318.SH')).toBeInTheDocument();
    expect(screen.getByTitle('中国平安 2318.HK')).toBeInTheDocument();
  });

  it('keeps the full symbol in text and title when a numbered listing has no name yet', () => {
    const { view } = show(<ListingText symbol="0700.HK" nameOnly />);
    expect(view.container.textContent).toBe('0700.HK');
    expect(screen.getByTitle('0700.HK')).toBeInTheDocument();
  });
});

describe('WatchingText', () => {
  it('names the numbered listings it has a quote for with their exchange suffix', async () => {
    const { client } = show(<WatchingText symbols={['NVDA', '0700.HK', '7203.T']} />);
    client.setQueryData(queryKeys.quote.detail('0700.HK'), { symbol: '0700.HK', name_local: '腾讯控股' });
    expect(await screen.findByText('Watching NVDA, 腾讯控股 HK, 7203.T')).toBeInTheDocument();
  });

  it('distinguishes same-name A/H listings by exchange suffix', async () => {
    const { client } = show(<WatchingText symbols={['601318.SH', '2318.HK']} />);
    client.setQueryData(queryKeys.quote.detail('601318.SH'), { symbol: '601318.SH', name_local: '中国平安' });
    client.setQueryData(queryKeys.quote.detail('2318.HK'), { symbol: '2318.HK', name_local: '中国平安' });
    expect(await screen.findByText('Watching 中国平安 SH, 中国平安 HK')).toBeInTheDocument();
  });
});
