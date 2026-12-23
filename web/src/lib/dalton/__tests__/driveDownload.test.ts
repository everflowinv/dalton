import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import { downloadFile } from '@/api/drive';

afterEach(() => vi.restoreAllMocks());

describe('Drive download through the server', () => {
  it('fetches the version the link names', async () => {
    const url = '/api/v1/drive/personal/content?id=e1&seq=3&download=true';
    const ok = { status: 200, statusText: 'OK', headers: {} };
    const get = vi.spyOn(api, 'get')
      .mockResolvedValueOnce({ ...ok, data: { url, signed: false, name: 's.bin' } })
      .mockResolvedValueOnce({ ...ok, data: new Blob(['x']) });
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => undefined }));
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);

    await downloadFile('personal', { id: 'e1', name: 's.bin' } as Parameters<typeof downloadFile>[1]);

    expect(get).toHaveBeenLastCalledWith(url, { responseType: 'blob' });
  });
});
