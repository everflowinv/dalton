import { api } from '@/api/client';

/** Where a browser redeems a large Drive file's download ticket; it needs no session header. */
export function driveTicketUrl(token: string): string {
  return api.getUri({ url: '/api/v1/dalton/workspace-files/download/drive', params: { dl_token: token } });
}
