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

  it('prints the name the list holds until then, alone where room is short', () => {
    const { view } = show(<ListingText symbol="7203.T" name="Toyota Motor Corporation" nameOnly />);
    expect(view.container.textContent).toBe('Toyota Motor');
  });
});

describe('WatchingText', () => {
  it('names the numbered listings it has a quote for among the symbols', async () => {
    const { client } = show(<WatchingText symbols={['NVDA', '0700.HK', '7203.T']} />);
    client.setQueryData(queryKeys.quote.detail('0700.HK'), { symbol: '0700.HK', name_local: '腾讯控股' });
    expect(await screen.findByText('Watching NVDA, 腾讯控股, 7203.T')).toBeInTheDocument();
  });
});
