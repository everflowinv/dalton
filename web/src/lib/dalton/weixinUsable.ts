import type { DaltonWeixinMemberAccountView } from '@/pages/Settings/utils/daltonApi';

/**
 * Whether the member's WeChat binding is actually usable for target selection
 * or forwarding. `bindings.weixin.linked` can remain true after expiration or
 * admin disable, so callers share this check against `weixin_account`.
 */
export function isWeixinAccountUsable(
  wxAccount: DaltonWeixinMemberAccountView | null | undefined,
): wxAccount is DaltonWeixinMemberAccountView & { platform_user_id: string } {
  return Boolean(
    wxAccount &&
      wxAccount.status === 'active' &&
      wxAccount.channel_enabled !== false &&
      wxAccount.member_allowed !== false &&
      wxAccount.platform_user_id,
  );
}
