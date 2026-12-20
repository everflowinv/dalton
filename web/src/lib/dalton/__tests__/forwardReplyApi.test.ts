import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '@/api/client';
import { forwardReply } from '../forwardReplyApi';

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      post: vi.fn(),
    },
  };
});

const postMock = vi.mocked(api.post);

describe('forwardReplyApi', () => {
  beforeEach(() => {
    postMock.mockReset();
  });

  it('posts to the forward-reply endpoint and returns the parsed body', async () => {
    postMock.mockResolvedValueOnce({
      data: { status: 'sent', code: null },
      status: 200,
      statusText: 'OK',
      headers: {},
    });

    const result = await forwardReply({
      thread_id: 'thread-1',
      response_id: 'resp-1',
      platform: 'feishu',
      request_id: 'req-1',
    });

    expect(postMock).toHaveBeenCalledWith('/api/v1/dalton/channels/forward-reply', {
      thread_id: 'thread-1',
      response_id: 'resp-1',
      platform: 'feishu',
      request_id: 'req-1',
    });
    expect(result).toEqual({ status: 'sent', code: null });
  });

  it('parses HTTP 409/4xx responses as normal results instead of throwing', async () => {
    postMock.mockRejectedValueOnce(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        data: { status: 'failed', code: 'reply_replaced' },
        status: 409,
        statusText: 'Conflict',
        headers: {},
      }),
    );

    const result = await forwardReply({
      thread_id: 'thread-1',
      response_id: 'resp-old',
      platform: 'feishu',
      request_id: 'req-2',
    });

    expect(result).toEqual({ status: 'failed', code: 'reply_replaced' });
  });

  it('rethrows network or 5xx errors without swallowing them', async () => {
    const err = new ApiError('Request failed with status code 503', 'ERR_BAD_RESPONSE', {
      data: { detail: 'service unavailable' },
      status: 503,
      statusText: 'Service Unavailable',
      headers: {},
    });
    postMock.mockRejectedValueOnce(err);

    await expect(
      forwardReply({
        thread_id: 'thread-1',
        response_id: 'resp-1',
        platform: 'discord',
        request_id: 'req-3',
      }),
    ).rejects.toBe(err);
  });
});
