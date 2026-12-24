import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getSharedMetadata = vi.hoisted(() => vi.fn());
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ isInitialized: true, userId: 'u-1' }),
}));
vi.mock('@/pages/SharedChat/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getSharedMetadata: (...args: unknown[]) => getSharedMetadata(...args),
}));

import { useShareMetadata } from '@/pages/SharedChat/useShareMetadata';

describe('a kept dashboard redirect', () => {
  beforeEach(() => {
    getSharedMetadata.mockReset();
  });

  it('is reported as failed, not followed, when the next read fails', async () => {
    const client = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    getSharedMetadata.mockResolvedValue({ kind: 'file', artifact_id: 'art-1', redirect_to: '/monitors/old' });
    const { result } = renderHook(() => useShareMetadata('code1234'), { wrapper });
    await waitFor(() => expect(result.current.data).toBeTruthy());
    expect(result.current.failed).toBe(false);

    // A client error settles at once; a server error goes through the retries first.
    getSharedMetadata.mockRejectedValue(Object.assign(new Error('refused'), { response: { status: 400 }, status: 400 }));
    act(() => result.current.refetch());
    await waitFor(() => expect(result.current.failed).toBe(true));
  });
});
