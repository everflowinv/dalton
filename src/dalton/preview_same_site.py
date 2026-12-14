"""Operator acceptance of a preview domain on the app's own site.

Upstream refuses to boot when ``PREVIEW_PROXY_BASE_URL`` shares a registrable
domain with the app: preview and artifact code could then send same-site
requests that carry the app's ``SameSite`` cookies and set cookies the app
receives. A deployment that accepts that risk for a while names the preview
host in ``DALTON_PREVIEW_SAME_SITE_ACCEPTED`` (for example
``preview.example.com``). Only that exact host is exempt, and only from the
same-site rule; a base that contains the app's host still refuses to boot.
"""

from __future__ import annotations

import logging

from src.dalton.settings import get_preview_same_site_accepted_host

logger = logging.getLogger(__name__)

_warned: set[str] = set()


def same_site_preview_accepted(base_host: str, app_host: str) -> bool:
    """Whether the operator accepted previews on *base_host* beside *app_host*."""
    accepted = get_preview_same_site_accepted_host()
    if not accepted or accepted != base_host:
        return False
    if base_host not in _warned:
        _warned.add(base_host)
        logger.warning(
            "Previews on %s share a site with the app (%s): accepted by "
            "DALTON_PREVIEW_SAME_SITE_ACCEPTED. Preview code can send same-site "
            "requests with the app's cookies and set cookies the app receives; "
            "move previews to a domain of their own.",
            base_host,
            app_host,
        )
    return True
