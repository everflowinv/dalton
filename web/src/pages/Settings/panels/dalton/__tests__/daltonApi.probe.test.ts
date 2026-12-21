import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ApiResponse, RequestConfig } from '@/api/client';
import type { DaltonProviderProbeResponse } from '@/pages/Settings/utils/daltonApi';

type ApiPost = <T = unknown>(url: string, data?: unknown, config?: RequestConfig) => Promise<ApiResponse<T>>;

const apiMock = vi.hoisted(() => ({
  post: vi.fn<ApiPost>(),
}));

vi.mock('@/api/client', () => ({ api: apiMock }));

import { probeDaltonProvider } from '@/pages/Settings/utils/daltonApi';

function okResponse<T>(data: T): ApiResponse<T> {
  return { data, status: 200, statusText: 'OK', headers: {} };
}

describe('probeDaltonProvider', () => {
  beforeEach(() => {
    apiMock.post.mockReset();
  });

  it('sends model_key when a model is specified and an empty body otherwise', async () => {
    const reply: DaltonProviderProbeResponse = {
      ok: true,
      provider: 'xai',
      model: 'grok-4.7',
      latency_ms: 120,
      reply: 'PONG',
      error_kind: null,
      message: 'OK',
    };
    apiMock.post.mockResolvedValue(okResponse(reply));

    await expect(probeDaltonProvider('xai', 'grok-4.7')).resolves.toEqual(reply);
    await expect(probeDaltonProvider('xai')).resolves.toEqual(reply);
    await expect(probeDaltonProvider('xai', null)).resolves.toEqual(reply);

    expect(apiMock.post.mock.calls).toEqual([
      ['/api/v1/dalton/providers/xai/probe', { model_key: 'grok-4.7' }],
      ['/api/v1/dalton/providers/xai/probe', {}],
      ['/api/v1/dalton/providers/xai/probe', {}],
    ]);
    expect(apiMock.post.mock.calls[0]?.[1]).not.toHaveProperty('model');
  });
});
