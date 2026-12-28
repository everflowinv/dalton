"""Dalton FastAPI router package."""

from __future__ import annotations

import sys

from fastapi import APIRouter

from src.dalton.app.chat_uploads import (
    router as _chat_uploads_router,
    sandbox_relay_router as _chat_uploads_sandbox_relay_router,
)
from src.dalton.app.oauth_native import (
    claude_router as _claude_oauth_native_router,
    router as _oauth_native_router,
    team_router as _team_oauth_native_router,
)
from src.dalton.app.public_og import router as _public_og_router
from src.dalton.app.router import router as _dalton_api_router
from src.dalton.app.transcriptions import router as _transcriptions_router
from src.dalton.app.watchlist import router as _watchlist_router
from src.dalton.app.workspace_file_download import (
    router as _workspace_file_download_router,
)
from src.dalton.auth.local_router import register_local_auth_routers
from src.dalton.deployment_credentials.router import (
    router as _deployment_credentials_router,
)
# DALTON-HOOK(monitors): mount monitor panel endpoints under /api/v1/dalton/monitors
from src.dalton.monitors.router import router as _monitors_router
# DALTON-HOOK(personal-integrations): mount personal calendar/mail OAuth & revocation endpoints
from src.dalton.app.integrations_router import router as _integrations_router
from src.dalton.app.feedback_router import router as _feedback_router
from src.dalton.fresh_eyes.router import router as _fresh_eyes_router
from src.dalton.app.report_profiles_router import router as _report_profiles_router
from src.dalton.app.thread_seen_router import router as _thread_seen_router
from src.dalton.app.web_push_router import router as _web_push_router
from src.dalton.plugin_loader import load_backend_extensions
from src.dalton.profile import is_core_profile
from src.dalton.settings import log_dalton_startup_warnings

log_dalton_startup_warnings()

dalton_router = APIRouter()
dalton_router.include_router(_dalton_api_router)
dalton_router.include_router(_watchlist_router)
dalton_router.include_router(_oauth_native_router)
dalton_router.include_router(_claude_oauth_native_router)
dalton_router.include_router(_team_oauth_native_router)
dalton_router.include_router(_public_og_router)
dalton_router.include_router(_transcriptions_router)
if is_core_profile():
    dalton_router.include_router(_chat_uploads_sandbox_relay_router)
dalton_router.include_router(_chat_uploads_router)
dalton_router.include_router(_workspace_file_download_router)
# DALTON-HOOK(monitors): include monitor panel router on dalton_router
dalton_router.include_router(_monitors_router)
dalton_router.include_router(_deployment_credentials_router)
# DALTON-HOOK(personal-integrations): include personal integrations router on dalton_router
dalton_router.include_router(_integrations_router)
dalton_router.include_router(_feedback_router)
dalton_router.include_router(_fresh_eyes_router)
dalton_router.include_router(_report_profiles_router)
dalton_router.include_router(_web_push_router)
dalton_router.include_router(_thread_seen_router)
for _ext_router in load_backend_extensions().routers:
    dalton_router.include_router(_ext_router)
register_local_auth_routers(dalton_router)

# Imported after dalton_router is bound on src.dalton.app because it reuses
# upstream request models from src.server.app.{api_keys,oauth}, which triggers
# src.server.app.setup when src.dalton.app is imported first.
from src.dalton.app.team_credentials_router import (  # noqa: E402
    api_keys_router as _team_api_keys_router,
    oauth_router as _team_oauth_router,
)
from src.dalton.app.team_skills_router import (  # noqa: E402
    router as _team_skills_router,
)
from src.dalton.shared_comments.router import (  # noqa: E402
    router as _shared_comments_router,
)

dalton_router.include_router(_team_api_keys_router)
dalton_router.include_router(_team_oauth_router)
dalton_router.include_router(_team_skills_router)
dalton_router.include_router(_shared_comments_router)

# If setup.py already ran app.include_router(dalton_router) while the import
# above was in flight, mount the deferred routers onto setup.app once.
_setup_mod = sys.modules.get("src.server.app.setup")
if _setup_mod is not None and hasattr(_setup_mod, "_dalton_oauth_first_router"):
    _mounted_paths = {getattr(r, "path", None) for r in _setup_mod.app.routes}
    if "/api/v1/dalton/team-credentials/api-keys" not in _mounted_paths:
        _setup_mod.app.include_router(_team_api_keys_router)
        _setup_mod.app.include_router(_team_oauth_router)
    if "/api/v1/dalton/team-skills" not in _mounted_paths:
        _setup_mod.app.include_router(_team_skills_router)
    if "/api/v1/dalton/shared-files/{artifact_id}/comments" not in _mounted_paths:
        _setup_mod.app.include_router(_shared_comments_router)

__all__ = ["dalton_router"]
