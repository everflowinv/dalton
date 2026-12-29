import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { resolveDefaultUserLocale } from '@/config/publicConfig';
import { followAccountLocale, useKeepAccountLocale } from '@/hooks/useLocaleChoice';
import { useUser } from '@/hooks/useUser';
import { isSupported } from '@/lib/locale';

/**
 * The language of a signed-in account that has none saved; one that is saved
 * is upstream's `useSyncUserLocale`. The deployment names it in public-config:
 * Everflow is zh-CN, applied on this page and never written to the account.
 * Where the deployment names none, the app is already in the browser's or the
 * cookie's language, and that is saved once so the agent writes in it too.
 */
export function useDeploymentLocale(): void {
  const { user } = useUser();
  const { i18n } = useTranslation();
  const keepAccountLocale = useKeepAccountLocale();
  const kept = useRef<string | null>(null);

  useEffect(() => {
    if (!user || isSupported(user.locale)) return;
    const deployment = resolveDefaultUserLocale();
    if (isSupported(deployment)) {
      followAccountLocale(i18n, deployment);
      return;
    }
    if (kept.current === user.user_id) return;
    kept.current = user.user_id;
    keepAccountLocale();
  }, [user, i18n, keepAccountLocale]);
}
