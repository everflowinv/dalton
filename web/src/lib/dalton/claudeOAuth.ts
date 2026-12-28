import { api } from '@/api/client';
import { oauthProviderPath, type CredentialScope } from '@/lib/dalton/credentialRoutes';

export async function initiateClaudeOAuth(
  scope?: CredentialScope,
): Promise<{ authorize_url: string; expires_at: string | null }> {
  const { data } = await api.post(`${oauthProviderPath('claude', scope)}/initiate`);
  const body = data as { authorize_url?: unknown; expires_at?: unknown };
  return {
    authorize_url: String(body.authorize_url ?? ''),
    expires_at: typeof body.expires_at === 'string' ? body.expires_at : null,
  };
}

export async function submitClaudeCallback(
  callbackInput: string,
  scope?: CredentialScope,
): Promise<void> {
  await api.post(`${oauthProviderPath('claude', scope)}/callback`, { callback_input: callbackInput });
}
