import React from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useUser } from '@/hooks/useUser';
import { applyLocale } from '@/hooks/useLocaleChoice';
import { useSyncUserLocale } from '@/hooks/useSyncUserLocale';
import { updateCurrentUser } from '@/api/user';
import { runAuthResets } from '@/lib/authResets';
import { getLocaleCookie, setLocaleCookie } from '@/lib/locale';
import { applyDaltonPublicConfig, resetDaltonPublicConfig } from '@/config/publicConfig';
import { useDeploymentLocale } from '../userLocale';

vi.mock('@/hooks/useUser', () => ({ useUser: vi.fn() }));
vi.mock('@/api/user', () => ({ updateCurrentUser: vi.fn() }));

const i18n = {
  language: 'en-US',
  changeLanguage: vi.fn(async (locale: string) => { i18n.language = locale; }),
  loadNamespaces: vi.fn(async () => undefined),
  hasResourceBundle: vi.fn(() => true),
  options: { ns: ['translation'] },
};
vi.mock('react-i18next', () => ({ useTranslation: () => ({ i18n }) }));

const account = (user: { user_id: string; locale: string | null } | null) =>
  vi.mocked(useUser).mockReturnValue({ user } as unknown as ReturnType<typeof useUser>);

/** The two hooks as App mounts them. */
const mount = () => {
  const client = new QueryClient();
  return renderHook(() => { useSyncUserLocale(); useDeploymentLocale(); }, {
    wrapper: ({ children }) => React.createElement(QueryClientProvider, { client }, children),
  });
};

describe('the language of a signed-in account', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    runAuthResets();
    document.cookie = 'locale=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT';
    i18n.language = 'en-US';
  });
  afterEach(() => resetDaltonPublicConfig());

  it.each([null, 'fr-FR'])('with %s saved, is zh-CN on Everflow over an English cookie, and nothing is saved', async (locale) => {
    setLocaleCookie('en-US');
    account({ user_id: 'u1', locale });
    mount();
    await waitFor(() => expect(i18n.language).toBe('zh-CN'));
    expect(getLocaleCookie()).toBe('zh-CN');
    expect(updateCurrentUser).not.toHaveBeenCalled();
  });

  it('is the saved one whatever the deployment names', async () => {
    i18n.language = 'zh-CN';
    account({ user_id: 'u1', locale: 'en-US' });
    mount();
    await waitFor(() => expect(i18n.language).toBe('en-US'));
    expect(updateCurrentUser).not.toHaveBeenCalled();
  });

  it('waits for the account, and leaves a language picked meanwhile', async () => {
    account(null);
    const { rerender } = mount();
    expect(i18n.changeLanguage).not.toHaveBeenCalled();

    await applyLocale(i18n as unknown as Parameters<typeof applyLocale>[0], 'en-US');
    account({ user_id: 'u1', locale: null });
    rerender();
    expect(i18n.language).toBe('en-US');
  });

  it("is the browser's where the deployment names none, saved once", async () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    vi.mocked(updateCurrentUser).mockRejectedValueOnce(new Error('network down'));
    account({ user_id: 'u1', locale: null });
    const { rerender } = mount();
    await waitFor(() => expect(updateCurrentUser).toHaveBeenCalledWith({ locale: 'en-US' }));

    account({ user_id: 'u1', locale: null });
    rerender();
    await Promise.resolve();
    expect(updateCurrentUser).toHaveBeenCalledTimes(1);
    expect(i18n.changeLanguage).not.toHaveBeenCalled();
    expect(getLocaleCookie()).toBeNull();
  });
});
