"""Default language resolution for a user who has not picked one.

``users.locale`` stays NULL until the user chooses a language in Settings
(upstream treats NULL as "no preference"). The fallback depends on the
deployment profile (``src.dalton.profile``):

- ``everflow`` profile: NULL/empty ``users.locale`` defaults to
  :data:`DEFAULT_USER_LOCALE` (``"zh-CN"``), matching the web UI.
- ``core`` profile: NULL/empty ``users.locale`` stays unset on the backend
  (no forced ``zh-CN``). 核心安装由前端首次登录时保存浏览器语言（``useSyncUserLocale``
  按 ``locale`` cookie → 浏览器语言 → ``en-US`` 解析后写入 ``users.locale``），
  此后界面与代理读取同一已保存值。

Keep :data:`DEFAULT_USER_LOCALE` in step with ``DALTON_DEFAULT_USER_LOCALE``
in ``web/src/lib/dalton/userLocale.ts``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, Optional

from src.dalton.profile import DeploymentProfile, resolve_profile

DEFAULT_USER_LOCALE = "zh-CN"


def card_locale_code(locale: str | None) -> Literal["zh", "en"]:
    """Normalize a locale string (e.g. ``zh-CN`` / ``en-US``) to ``"zh"`` or ``"en"``."""
    return "zh" if str(locale or "").strip().lower().startswith("zh") else "en"


async def resolve_user_locale(
    user_id: str,
    *,
    user: Optional[Mapping[str, Any]] = None,
    deployment_profile: Optional[DeploymentProfile] = None,
) -> Literal["zh-CN", "en-US"]:
    """Resolve ``"zh-CN"`` or ``"en-US"`` from the user's saved account locale.

    Reads ``users.locale`` (never request locale) so preset fields and
    confirmation cards follow the account setting across web and channel
    surfaces. Falls back to :func:`default_user_locale` and then ``"en-US"``
    when ``users.locale`` is unset.
    """
    row = user
    if row is None:
        uid = str(user_id or "").strip()
        if uid:
            from src.server.database import user as user_db

            row = await user_db.get_user(uid)
    saved = str(row.get("locale") or "").strip() if isinstance(row, Mapping) else ""
    chosen = saved or default_user_locale(deployment_profile) or "en-US"
    return "zh-CN" if card_locale_code(chosen) == "zh" else "en-US"


def default_user_locale(
    deployment_profile: Optional[DeploymentProfile] = None,
) -> Optional[str]:
    """Return the fallback locale for an unset ``users.locale`` under the active profile.

    - ``everflow`` profile: ``DEFAULT_USER_LOCALE`` (``"zh-CN"``).
    - ``core`` profile: ``None``. The web UI saves the language it detected
      (cookie, then browser) to the account on first sign-in, so the agent reads
      that saved value from then on.
    """
    active = resolve_profile() if deployment_profile is None else deployment_profile
    if active is DeploymentProfile.CORE:
        return None
    return DEFAULT_USER_LOCALE


def with_default_locale(
    profile: Optional[dict[str, Any]],
    *,
    deployment_profile: Optional[DeploymentProfile] = None,
) -> Optional[dict[str, Any]]:
    """Return ``profile`` with a NULL/empty ``locale`` filled per deployment profile.

    - ``everflow`` profile: fills NULL/empty ``locale`` with :data:`DEFAULT_USER_LOCALE`.
    - ``core`` profile: leaves NULL/empty ``locale`` untouched.
    - ``None`` (the profile read failed) stays ``None`` so callers keep omitting
      the profile block. The input is not mutated: it may be a cached object.
    """
    if profile is None or profile.get("locale"):
        return profile
    fallback = default_user_locale(deployment_profile)
    if fallback is None:
        return profile
    return {**profile, "locale": fallback}
