"""Dalton d089: migrate team-shared credentials from legacy holder to COMPANY_SYSTEM_USER_ID.

Idempotently moves team-shared credentials from ``dalton_credential_holder.holder_user_id``
to the fixed company system owner (``system:dalton-company``):

- Legacy custom providers on the holder (``user_preferences.model_preference.custom_providers``,
  their associated ``custom_models``, and their encrypted ``user_api_keys`` rows) are promoted
  into ``dalton_team_model_catalog`` provider variants and ``dalton_catalog_provider_credentials``,
  then removed from the holder's personal preferences and ``user_api_keys``.
- Remaining ``user_api_keys`` rows on the holder move to ``COMPANY_SYSTEM_USER_ID``.
- ``user_oauth_tokens`` rows on the holder move to ``COMPANY_SYSTEM_USER_ID``, EXCEPT the
  local CLI setup-token provider (``CLAUDE_CODE_PROVIDER``), which always stays on the original
  human user.
- ``users.byok_enabled`` and ``user_preferences.other_preference->'dalton_team_base_url_classes'``
  move to ``COMPANY_SYSTEM_USER_ID``.
- ``dalton_credential_holder`` is left intact so ``downgrade()`` can move ``user_api_keys``,
  ``user_oauth_tokens``, ``users.byok_enabled``, and ``dalton_team_base_url_classes`` back to
  the original human holder verbatim. Promoted team catalog provider variants cannot be
  losslessly demoted if subsequent catalog revisions reference them, so ``downgrade()`` leaves
  catalog variants and ``dalton_catalog_provider_credentials`` intact and logs that fact.

Revision ID: d089
Revises: d088
Create Date: 2026-12-17
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from src.dalton.company_identity import (
    COMPANY_SYSTEM_EMAIL,
    COMPANY_SYSTEM_NAME,
    COMPANY_SYSTEM_USER_ID,
)
from src.dalton.llm.egress_policy import (
    TEAM_BASE_URL_CLASSES_PREF_KEY,
    canonical_url_key,
)
from src.dalton.services.team_model_catalog.constants import compute_payload_sha256
from src.server.database.oauth_tokens import CLAUDE_CODE_PROVIDER

logger = logging.getLogger(__name__)

revision: str = "d089"
down_revision: str | None = "d088"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATALOG_SCHEMA = "dalton-team-model-catalog/1"


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            return {}
    return {}


def _as_bytes(raw: Any) -> bytes:
    if isinstance(raw, memoryview):
        return raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return str(raw).encode("utf-8")


def _resolve_parent_sdk_and_base_url(parent_provider: str) -> tuple[str, str]:
    """Best-effort lookup of a parent provider's SDK and default base_url from manifest."""
    try:
        from src.llms.llm import LLM

        info = LLM.get_model_config().get_provider_info(parent_provider) or {}
        sdk = str(info.get("sdk") or parent_provider).strip() or parent_provider
        base_url = str(info.get("base_url") or "").strip()
        return sdk, base_url
    except Exception:
        return parent_provider, ""


def _read_legacy_holder_row(conn: Any) -> tuple[bool, str | None]:
    """Return ``(row_exists, holder_user_id)`` from ``dalton_credential_holder``."""
    reg = conn.execute(
        sa.text("SELECT to_regclass('public.dalton_credential_holder')")
    ).scalar()
    if not reg:
        return False, None
    row = conn.execute(
        sa.text(
            "SELECT holder_user_id FROM dalton_credential_holder WHERE singleton_id = 1"
        )
    ).fetchone()
    if row is None:
        return False, None
    holder = str(row[0]).strip() if row[0] else ""
    return True, (holder or None)


def _read_legacy_holder_id(conn: Any) -> str | None:
    """Return the singleton ``dalton_credential_holder.holder_user_id``, or None."""
    _exists, holder = _read_legacy_holder_row(conn)
    return holder


def _relax_holder_fk_for_removal(conn: Any) -> None:
    """Allow deleting the legacy holder user by switching the FK to ``ON DELETE SET NULL``."""
    reg = conn.execute(
        sa.text("SELECT to_regclass('public.dalton_credential_holder')")
    ).scalar()
    if not reg:
        return
    conn.execute(
        sa.text(
            "ALTER TABLE dalton_credential_holder "
            "ALTER COLUMN holder_user_id DROP NOT NULL"
        )
    )
    conn.execute(
        sa.text(
            """
            DO $$
            DECLARE r RECORD;
            BEGIN
                FOR r IN
                    SELECT c.conname
                    FROM pg_constraint c
                    WHERE c.conrelid = 'public.dalton_credential_holder'::regclass
                      AND c.contype = 'f'
                LOOP
                    EXECUTE format(
                        'ALTER TABLE public.dalton_credential_holder DROP CONSTRAINT %I',
                        r.conname
                    );
                END LOOP;
            END $$;
            """
        )
    )
    conn.execute(
        sa.text(
            "ALTER TABLE dalton_credential_holder "
            "ADD CONSTRAINT dalton_credential_holder_holder_user_id_fkey "
            "FOREIGN KEY (holder_user_id) REFERENCES users(user_id) ON DELETE SET NULL"
        )
    )


def _restore_holder_fk_restrict(conn: Any) -> None:
    """Restore ``holder_user_id NOT NULL`` and ``ON DELETE RESTRICT`` on downgrade."""
    reg = conn.execute(
        sa.text("SELECT to_regclass('public.dalton_credential_holder')")
    ).scalar()
    if not reg:
        return
    conn.execute(
        sa.text(
            """
            DO $$
            DECLARE r RECORD;
            BEGIN
                FOR r IN
                    SELECT c.conname
                    FROM pg_constraint c
                    WHERE c.conrelid = 'public.dalton_credential_holder'::regclass
                      AND c.contype = 'f'
                LOOP
                    EXECUTE format(
                        'ALTER TABLE public.dalton_credential_holder DROP CONSTRAINT %I',
                        r.conname
                    );
                END LOOP;
            END $$;
            """
        )
    )
    conn.execute(
        sa.text(
            "ALTER TABLE dalton_credential_holder "
            "ALTER COLUMN holder_user_id SET NOT NULL"
        )
    )
    conn.execute(
        sa.text(
            "ALTER TABLE dalton_credential_holder "
            "ADD CONSTRAINT dalton_credential_holder_holder_user_id_fkey "
            "FOREIGN KEY (holder_user_id) REFERENCES users(user_id) ON DELETE RESTRICT"
        )
    )


def _migrate_holder_custom_providers(
    conn: Any,
    holder_user_id: str,
) -> tuple[int, int]:
    """Promote holder's legacy custom providers/models into team model catalog variants.

    Returns ``(variants_promoted, models_promoted)``.
    """
    pref_row = conn.execute(
        sa.text(
            "SELECT model_preference, other_preference "
            "FROM user_preferences WHERE user_id = :holder_id"
        ),
        {"holder_id": holder_user_id},
    ).fetchone()
    if not pref_row:
        return 0, 0

    model_pref = _parse_json_obj(pref_row[0])
    other_pref = _parse_json_obj(pref_row[1])
    raw_cps = model_pref.get("custom_providers")
    source_in_other = False
    if not isinstance(raw_cps, list) or not raw_cps:
        raw_cps = other_pref.get("custom_providers")
        if isinstance(raw_cps, list) and raw_cps:
            source_in_other = True
        else:
            return 0, 0

    valid_cps: list[dict[str, Any]] = []
    for cp in raw_cps:
        if not isinstance(cp, dict):
            continue
        slug = str(cp.get("name") or "").strip()
        parent = str(cp.get("parent_provider") or "").strip()
        if slug and parent:
            valid_cps.append(cp)
    if not valid_cps:
        return 0, 0

    catalog_reg = conn.execute(
        sa.text("SELECT to_regclass('public.dalton_team_model_catalog')")
    ).scalar()
    if not catalog_reg:
        return 0, 0

    cat_row = conn.execute(
        sa.text(
            "SELECT revision, payload FROM dalton_team_model_catalog "
            "WHERE singleton_id = 1 FOR UPDATE"
        )
    ).fetchone()
    if not cat_row:
        return 0, 0

    cur_rev = int(cat_row[0] or 0)
    next_payload = _parse_json_obj(cat_row[1])
    next_payload.setdefault("schema", _CATALOG_SCHEMA)
    prov_block = next_payload.setdefault("providers", {})
    variants_by_group = prov_block.setdefault("provider_variants", {})
    models_map = next_payload.setdefault("models", {})

    slugs = [str(cp["name"]).strip() for cp in valid_cps]
    key_rows = conn.execute(
        sa.text(
            "SELECT provider, api_key, base_url FROM user_api_keys "
            "WHERE user_id = :holder_id AND provider = ANY(:slugs) "
            "ORDER BY provider FOR UPDATE"
        ),
        {"holder_id": holder_user_id, "slugs": slugs},
    ).fetchall()
    keys_by_slug: dict[str, tuple[bytes, str | None]] = {
        str(r[0]): (_as_bytes(r[1]), str(r[2]).strip() if r[2] else None)
        for r in key_rows
    }

    if keys_by_slug:
        conflict_rows = conn.execute(
            sa.text(
                "SELECT provider_slug FROM dalton_catalog_provider_credentials "
                "WHERE provider_slug = ANY(:slugs) ORDER BY provider_slug FOR UPDATE"
            ),
            {"slugs": sorted(keys_by_slug)},
        ).fetchall()
        conflict_slugs = sorted(str(r[0]) for r in conflict_rows if r and r[0])
        if conflict_slugs:
            raise RuntimeError(
                "d089 upgrade aborted: dalton_catalog_provider_credentials already has "
                f"rows for provider_slug(s) {conflict_slugs} while holder {holder_user_id!r} "
                "also holds user_api_keys for them. Inspect both tables, remove or reconcile "
                "the duplicate row(s), and re-run alembic upgrade."
            )

    raw_custom_models = (
        other_pref.get("custom_models")
        if source_in_other
        else model_pref.get("custom_models")
    )
    custom_models = raw_custom_models if isinstance(raw_custom_models, list) else []

    valid_slugs = set(slugs)
    conflict_models = sorted(
        {
            str(cm.get("name") or "").strip()
            for cm in custom_models
            if isinstance(cm, dict)
            and str(cm.get("provider") or "").strip() in valid_slugs
            and str(cm.get("name") or "").strip() in models_map
        }
    )
    if conflict_models:
        raise RuntimeError(
            "d089 upgrade aborted: dalton_team_model_catalog already defines model(s) "
            f"{conflict_models} conflicting with holder {holder_user_id!r}'s custom_models. "
            "Rename or remove the duplicate model(s) before re-running alembic upgrade."
        )

    migrated_slugs: set[str] = set()
    variants_promoted = 0
    models_promoted = 0

    for cp in valid_cps:
        slug = str(cp["name"]).strip()
        parent = str(cp["parent_provider"]).strip()
        default_sdk, default_base_url = _resolve_parent_sdk_and_base_url(parent)
        sdk = str(cp.get("sdk") or default_sdk).strip() or default_sdk
        key_tuple = keys_by_slug.get(slug)
        raw_base_url = (
            (key_tuple[1] if key_tuple and key_tuple[1] else None)
            or str(cp.get("base_url") or "").strip()
            or default_base_url
        )

        grp_map = variants_by_group.setdefault(parent, {})
        if slug not in grp_map:
            variant_entry: dict[str, Any] = {
                "display_name": str(cp.get("display_name") or slug).strip(),
                "sdk": sdk,
                "parent_provider": parent,
                "access_type": "api_key",
                "billing": "byok",
                "base_url": raw_base_url,
                "catalog_defined": True,
            }
            if "use_response_api" in cp and cp["use_response_api"] is not None:
                variant_entry["use_response_api"] = bool(cp["use_response_api"])
            grp_map[slug] = variant_entry
            variants_promoted += 1

        if key_tuple is not None:
            enc_bytes, _ = key_tuple
            bound_url = raw_base_url or ""
            canonical_bound = canonical_url_key(bound_url) or bound_url
            fingerprint = f"sha256:{hashlib.sha256(enc_bytes).hexdigest()[:16]}"
            conn.execute(
                sa.text(
                    """
                    INSERT INTO dalton_catalog_provider_credentials (
                        provider_slug, encrypted_api_key, bound_base_url,
                        canonical_bound_url, key_fingerprint, updated_by, updated_at
                    )
                    VALUES (
                        :slug, :enc_key, :bound_url, :canonical_url,
                        :fingerprint, :updated_by, NOW()
                    )
                    """
                ),
                {
                    "slug": slug,
                    "enc_key": enc_bytes,
                    "bound_url": bound_url,
                    "canonical_url": canonical_bound,
                    "fingerprint": fingerprint,
                    "updated_by": COMPANY_SYSTEM_USER_ID,
                },
            )
            dst_cred_row = conn.execute(
                sa.text(
                    "SELECT encrypted_api_key FROM dalton_catalog_provider_credentials "
                    "WHERE provider_slug = :slug"
                ),
                {"slug": slug},
            ).fetchone()
            assert dst_cred_row is not None and _as_bytes(dst_cred_row[0]) == enc_bytes, (
                f"d089 catalog credential ciphertext verification failed for {slug!r}"
            )
            conn.execute(
                sa.text(
                    "DELETE FROM user_api_keys "
                    "WHERE user_id = :holder_id AND provider = :slug"
                ),
                {"holder_id": holder_user_id, "slug": slug},
            )

        migrated_slugs.add(slug)

    remaining_models: list[Any] = []
    for cm in custom_models:
        if (
            isinstance(cm, dict)
            and str(cm.get("provider") or "").strip() in migrated_slugs
        ):
            model_name = str(cm.get("name") or "").strip()
            model_id = str(cm.get("model_id") or model_name).strip()
            provider_slug = str(cm.get("provider") or "").strip()
            if model_name and model_name not in models_map:
                entry: dict[str, Any] = {
                    "provider": provider_slug,
                    "model_id": model_id,
                    "display_name": str(cm.get("display_name") or model_name).strip(),
                }
                if isinstance(cm.get("parameters"), dict):
                    entry["parameters"] = cm["parameters"]
                models_map[model_name] = entry
                models_promoted += 1
        else:
            remaining_models.append(cm)

    if variants_promoted > 0 or models_promoted > 0:
        new_rev = cur_rev + 1
        payload_json = json.dumps(next_payload, sort_keys=True)
        payload_sha = compute_payload_sha256(next_payload)
        conn.execute(
            sa.text(
                """
                UPDATE dalton_team_model_catalog
                SET revision = :rev,
                    payload = CAST(:payload AS jsonb),
                    payload_sha256 = :sha,
                    updated_by = :actor,
                    updated_at = NOW()
                WHERE singleton_id = 1
                """
            ),
            {
                "rev": new_rev,
                "payload": payload_json,
                "sha": payload_sha,
                "actor": COMPANY_SYSTEM_USER_ID,
            },
        )
        conn.execute(
            sa.text(
                """
                INSERT INTO dalton_team_model_catalog_revisions (
                    revision, action, target_keys, payload, payload_sha256,
                    diff_summary, side_effects, comment, actor_user_id, created_at
                )
                VALUES (
                    :rev, 'upsert_provider_variant', :targets,
                    CAST(:payload AS jsonb), :sha,
                    CAST(:diff AS jsonb), '[]'::jsonb,
                    :comment, :actor, NOW()
                )
                ON CONFLICT (revision) DO NOTHING
                """
            ),
            {
                "rev": new_rev,
                "targets": sorted(migrated_slugs),
                "payload": payload_json,
                "sha": payload_sha,
                "diff": json.dumps(
                    {
                        "migration": "d089",
                        "source_holder_user_id": holder_user_id,
                        "provider_slugs": sorted(migrated_slugs),
                        "variants_promoted": variants_promoted,
                        "models_promoted": models_promoted,
                    },
                    sort_keys=True,
                ),
                "comment": "d089: migrated legacy team custom providers into catalog variants",
                "actor": COMPANY_SYSTEM_USER_ID,
            },
        )

    remaining_cps = [
        cp
        for cp in raw_cps
        if not (isinstance(cp, dict) and str(cp.get("name") or "").strip() in migrated_slugs)
    ]
    if source_in_other:
        other_pref["custom_providers"] = remaining_cps
        if isinstance(raw_custom_models, list):
            other_pref["custom_models"] = remaining_models
        conn.execute(
            sa.text(
                "UPDATE user_preferences "
                "SET other_preference = CAST(:pref AS jsonb), updated_at = NOW() "
                "WHERE user_id = :holder_id"
            ),
            {"pref": json.dumps(other_pref), "holder_id": holder_user_id},
        )
    else:
        model_pref["custom_providers"] = remaining_cps
        if isinstance(raw_custom_models, list):
            model_pref["custom_models"] = remaining_models
        conn.execute(
            sa.text(
                "UPDATE user_preferences "
                "SET model_preference = CAST(:pref AS jsonb), updated_at = NOW() "
                "WHERE user_id = :holder_id"
            ),
            {"pref": json.dumps(model_pref), "holder_id": holder_user_id},
        )

    return variants_promoted, models_promoted


def _move_user_api_keys(
    conn: Any,
    *,
    src_user_id: str,
    dst_user_id: str,
    direction: str,
) -> int:
    """Losslessly move ``user_api_keys`` rows from ``src_user_id`` to ``dst_user_id``.

    Locks source rows ``FOR UPDATE``, aborts with a clear remediation error if any
    ``(dst_user_id, provider)`` conflict exists, moves via ``UPDATE``, and verifies
    destination ciphertext identity and zero remaining source rows.
    """
    src_rows = conn.execute(
        sa.text(
            "SELECT provider, api_key FROM user_api_keys "
            "WHERE user_id = :src_id ORDER BY provider FOR UPDATE"
        ),
        {"src_id": src_user_id},
    ).fetchall()
    if not src_rows:
        return 0
    expected_ciphertexts: dict[str, bytes] = {
        str(r[0]): _as_bytes(r[1]) for r in src_rows
    }
    providers = sorted(expected_ciphertexts)

    conflict_rows = conn.execute(
        sa.text(
            "SELECT provider FROM user_api_keys "
            "WHERE user_id = :dst_id AND provider = ANY(:providers) "
            "ORDER BY provider FOR UPDATE"
        ),
        {"dst_id": dst_user_id, "providers": providers},
    ).fetchall()
    conflicts = sorted(str(r[0]) for r in conflict_rows if r and r[0])
    if conflicts:
        raise RuntimeError(
            f"d089 {direction} aborted: user_api_keys conflict on destination user "
            f"{dst_user_id!r} for provider(s) {conflicts} (source user {src_user_id!r}). "
            "Inspect both rows in user_api_keys, delete or reconcile the conflicting "
            f"destination row(s), and re-run alembic {direction}."
        )

    conn.execute(
        sa.text(
            "UPDATE user_api_keys SET user_id = :dst_id WHERE user_id = :src_id"
        ),
        {"dst_id": dst_user_id, "src_id": src_user_id},
    )

    dst_rows = conn.execute(
        sa.text(
            "SELECT provider, api_key FROM user_api_keys "
            "WHERE user_id = :dst_id AND provider = ANY(:providers) ORDER BY provider"
        ),
        {"dst_id": dst_user_id, "providers": providers},
    ).fetchall()
    actual_ciphertexts = {str(r[0]): _as_bytes(r[1]) for r in dst_rows}
    assert actual_ciphertexts == expected_ciphertexts, (
        f"d089 {direction} user_api_keys ciphertext verification failed for "
        f"providers={providers}"
    )
    remaining = int(
        conn.execute(
            sa.text("SELECT COUNT(*) FROM user_api_keys WHERE user_id = :src_id"),
            {"src_id": src_user_id},
        ).scalar()
        or 0
    )
    assert remaining == 0, (
        f"d089 {direction} expected 0 user_api_keys left on {src_user_id!r}, found {remaining}"
    )
    return len(providers)


def _move_user_oauth_tokens(
    conn: Any,
    *,
    src_user_id: str,
    dst_user_id: str,
    direction: str,
) -> int:
    """Losslessly move non-CLI ``user_oauth_tokens`` rows from ``src_user_id`` to ``dst_user_id``.

    Locks source rows ``FOR UPDATE``, aborts on any ``(dst_user_id, provider)`` conflict,
    moves via ``UPDATE``, and verifies destination ``(access_token, refresh_token)``
    ciphertexts match source rows verbatim.
    """
    src_rows = conn.execute(
        sa.text(
            "SELECT provider, access_token, refresh_token FROM user_oauth_tokens "
            "WHERE user_id = :src_id AND provider <> :excluded "
            "ORDER BY provider FOR UPDATE"
        ),
        {"src_id": src_user_id, "excluded": CLAUDE_CODE_PROVIDER},
    ).fetchall()
    if not src_rows:
        return 0
    expected_ciphertexts: dict[str, tuple[bytes, bytes]] = {
        str(r[0]): (_as_bytes(r[1]), _as_bytes(r[2])) for r in src_rows
    }
    providers = sorted(expected_ciphertexts)

    conflict_rows = conn.execute(
        sa.text(
            "SELECT provider FROM user_oauth_tokens "
            "WHERE user_id = :dst_id AND provider = ANY(:providers) "
            "ORDER BY provider FOR UPDATE"
        ),
        {"dst_id": dst_user_id, "providers": providers},
    ).fetchall()
    conflicts = sorted(str(r[0]) for r in conflict_rows if r and r[0])
    if conflicts:
        raise RuntimeError(
            f"d089 {direction} aborted: user_oauth_tokens conflict on destination user "
            f"{dst_user_id!r} for provider(s) {conflicts} (source user {src_user_id!r}). "
            "Inspect both rows in user_oauth_tokens, delete or reconcile the conflicting "
            f"destination row(s), and re-run alembic {direction}."
        )

    conn.execute(
        sa.text(
            "UPDATE user_oauth_tokens SET user_id = :dst_id "
            "WHERE user_id = :src_id AND provider <> :excluded"
        ),
        {
            "dst_id": dst_user_id,
            "src_id": src_user_id,
            "excluded": CLAUDE_CODE_PROVIDER,
        },
    )

    dst_rows = conn.execute(
        sa.text(
            "SELECT provider, access_token, refresh_token FROM user_oauth_tokens "
            "WHERE user_id = :dst_id AND provider = ANY(:providers) ORDER BY provider"
        ),
        {"dst_id": dst_user_id, "providers": providers},
    ).fetchall()
    actual_ciphertexts = {
        str(r[0]): (_as_bytes(r[1]), _as_bytes(r[2])) for r in dst_rows
    }
    assert actual_ciphertexts == expected_ciphertexts, (
        f"d089 {direction} user_oauth_tokens ciphertext verification failed for "
        f"providers={providers}"
    )
    remaining = int(
        conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM user_oauth_tokens "
                "WHERE user_id = :src_id AND provider <> :excluded"
            ),
            {"src_id": src_user_id, "excluded": CLAUDE_CODE_PROVIDER},
        ).scalar()
        or 0
    )
    assert remaining == 0, (
        f"d089 {direction} expected 0 team user_oauth_tokens left on {src_user_id!r}, "
        f"found {remaining}"
    )
    return len(providers)


def _move_team_base_url_classes(
    conn: Any,
    *,
    src_user_id: str,
    dst_user_id: str,
) -> int:
    """Move ``other_preference->'dalton_team_base_url_classes'`` from src to dst.

    On URL key conflict, the source value takes precedence so migrating rows
    never silently lose their recorded address class.
    """
    src_row = conn.execute(
        sa.text(
            "SELECT other_preference FROM user_preferences WHERE user_id = :uid FOR UPDATE"
        ),
        {"uid": src_user_id},
    ).fetchone()
    if not src_row:
        return 0
    src_other = _parse_json_obj(src_row[0])
    src_classes = src_other.get(TEAM_BASE_URL_CLASSES_PREF_KEY)
    if not isinstance(src_classes, dict) or not src_classes:
        return 0

    conn.execute(
        sa.text(
            """
            INSERT INTO user_preferences (
                user_preference_id, user_id, other_preference, created_at, updated_at
            )
            VALUES (gen_random_uuid(), :dst_uid, '{}'::jsonb, NOW(), NOW())
            ON CONFLICT (user_id) DO NOTHING
            """
        ),
        {"dst_uid": dst_user_id},
    )
    dst_row = conn.execute(
        sa.text(
            "SELECT other_preference FROM user_preferences WHERE user_id = :uid FOR UPDATE"
        ),
        {"uid": dst_user_id},
    ).fetchone()
    dst_other = _parse_json_obj(dst_row[0] if dst_row else None)
    existing_dst = dst_other.get(TEAM_BASE_URL_CLASSES_PREF_KEY)
    merged = dict(existing_dst) if isinstance(existing_dst, dict) else {}
    merged.update(src_classes)
    dst_other[TEAM_BASE_URL_CLASSES_PREF_KEY] = merged

    conn.execute(
        sa.text(
            "UPDATE user_preferences "
            "SET other_preference = CAST(:pref AS jsonb), updated_at = NOW() "
            "WHERE user_id = :uid"
        ),
        {"pref": json.dumps(dst_other), "uid": dst_user_id},
    )
    src_other.pop(TEAM_BASE_URL_CLASSES_PREF_KEY, None)
    conn.execute(
        sa.text(
            "UPDATE user_preferences "
            "SET other_preference = CAST(:pref AS jsonb), updated_at = NOW() "
            "WHERE user_id = :uid"
        ),
        {"pref": json.dumps(src_other), "uid": src_user_id},
    )
    return len(src_classes)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    conn = op.get_bind()

    # Relax FK on dalton_credential_holder so removing the legacy holder user is never blocked.
    _relax_holder_fk_for_removal(conn)

    holder_user_id = _read_legacy_holder_id(conn)
    if not holder_user_id or holder_user_id == COMPANY_SYSTEM_USER_ID:
        logger.info(
            "[d089] upgrade no-op: holder_user_id=%r", holder_user_id
        )
        return

    # Ensure COMPANY_SYSTEM_USER_ID exists in users (idempotent safeguard over d035).
    conn.execute(
        sa.text(
            """
            INSERT INTO users (user_id, email, name, created_at, updated_at)
            VALUES (:team_id, :email, :name, NOW(), NOW())
            ON CONFLICT (user_id) DO NOTHING
            """
        ),
        {
            "team_id": COMPANY_SYSTEM_USER_ID,
            "email": COMPANY_SYSTEM_EMAIL,
            "name": COMPANY_SYSTEM_NAME,
        },
    )

    # 1. Promote legacy holder custom providers & models into team catalog variants.
    variants_promoted, models_promoted = _migrate_holder_custom_providers(
        conn, holder_user_id
    )

    # 2. Move remaining user_api_keys rows from holder to COMPANY_SYSTEM_USER_ID.
    src_api_keys_count = _move_user_api_keys(
        conn,
        src_user_id=holder_user_id,
        dst_user_id=COMPANY_SYSTEM_USER_ID,
        direction="upgrade",
    )

    # 3. Move user_oauth_tokens rows excluding CLAUDE_CODE_PROVIDER.
    preserved_cli_before = int(
        conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM user_oauth_tokens "
                "WHERE user_id = :holder_id AND provider = :excluded"
            ),
            {"holder_id": holder_user_id, "excluded": CLAUDE_CODE_PROVIDER},
        ).scalar()
        or 0
    )
    src_oauth_count = _move_user_oauth_tokens(
        conn,
        src_user_id=holder_user_id,
        dst_user_id=COMPANY_SYSTEM_USER_ID,
        direction="upgrade",
    )
    preserved_cli_after = int(
        conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM user_oauth_tokens "
                "WHERE user_id = :holder_id AND provider = :excluded"
            ),
            {"holder_id": holder_user_id, "excluded": CLAUDE_CODE_PROVIDER},
        ).scalar()
        or 0
    )
    assert preserved_cli_after == preserved_cli_before, (
        "d089 must preserve local CLI setup-token rows on the original human holder"
    )

    # 4. Move users.byok_enabled verbatim from holder to COMPANY_SYSTEM_USER_ID,
    #    preserving the team system user's pre-migration value for lossless downgrade.
    conn.execute(
        sa.text(
            "ALTER TABLE dalton_credential_holder "
            "ADD COLUMN IF NOT EXISTS pre_d089_team_byok_enabled BOOLEAN NULL"
        )
    )
    holder_meta_row = conn.execute(
        sa.text(
            "SELECT pre_d089_team_byok_enabled FROM dalton_credential_holder "
            "WHERE singleton_id = 1 FOR UPDATE"
        )
    ).fetchone()
    pre_recorded = holder_meta_row[0] if holder_meta_row is not None else None
    byok_moved = False
    if pre_recorded is None:
        user_byok_rows = conn.execute(
            sa.text(
                "SELECT user_id, byok_enabled FROM users "
                "WHERE user_id IN (:holder_id, :team_id) ORDER BY user_id FOR UPDATE"
            ),
            {"holder_id": holder_user_id, "team_id": COMPANY_SYSTEM_USER_ID},
        ).fetchall()
        byok_map = {str(r[0]): bool(r[1]) for r in user_byok_rows}
        holder_byok = byok_map.get(holder_user_id, False)
        prev_team_byok = byok_map.get(COMPANY_SYSTEM_USER_ID, False)
        conn.execute(
            sa.text(
                "UPDATE dalton_credential_holder "
                "SET pre_d089_team_byok_enabled = :prev_team_byok "
                "WHERE singleton_id = 1"
            ),
            {"prev_team_byok": prev_team_byok},
        )
        conn.execute(
            sa.text(
                "UPDATE users SET byok_enabled = :val, updated_at = NOW() "
                "WHERE user_id = :team_id"
            ),
            {"val": holder_byok, "team_id": COMPANY_SYSTEM_USER_ID},
        )
        conn.execute(
            sa.text(
                "UPDATE users SET byok_enabled = FALSE, updated_at = NOW() "
                "WHERE user_id = :holder_id"
            ),
            {"holder_id": holder_user_id},
        )
        byok_moved = True

    # 5. Move dalton_team_base_url_classes from holder to COMPANY_SYSTEM_USER_ID.
    url_classes_moved = _move_team_base_url_classes(
        conn, src_user_id=holder_user_id, dst_user_id=COMPANY_SYSTEM_USER_ID
    )

    logger.info(
        "[d089] upgrade complete: holder=%s -> team=%s api_keys=%d oauth=%d "
        "preserved_cli=%d byok_moved=%s url_classes=%d catalog_variants=%d catalog_models=%d",
        holder_user_id,
        COMPANY_SYSTEM_USER_ID,
        src_api_keys_count,
        src_oauth_count,
        preserved_cli_after,
        byok_moved,
        url_classes_moved,
        variants_promoted,
        models_promoted,
    )


def downgrade() -> None:
    """Move migrated team credentials back from COMPANY_SYSTEM_USER_ID to legacy holder.

    Restores ``user_api_keys``, non-CLI ``user_oauth_tokens``, ``users.byok_enabled``,
    and ``user_preferences.other_preference->'dalton_team_base_url_classes'``.

    Aborts without mutating rows if:
    - The legacy holder user was deleted (``holder_user_id IS NULL`` or missing from ``users``);
    - The legacy holder already owns any personal ``user_api_keys`` or non-CLI
      ``user_oauth_tokens`` rows (regardless of whether providers overlap with team rows).

    Note: Legacy custom providers promoted into ``dalton_team_model_catalog`` and
    ``dalton_catalog_provider_credentials`` are intentionally left intact because
    subsequent team catalog revisions may depend on those provider variants and
    demoting them automatically cannot be guaranteed lossless.
    """
    op.execute("SET LOCAL lock_timeout = '5s'")
    conn = op.get_bind()

    holder_row_exists, holder_user_id = _read_legacy_holder_row(conn)
    if not holder_row_exists:
        _restore_holder_fk_restrict(conn)
        logger.info("[d089] downgrade no-op: no dalton_credential_holder row")
        return
    if not holder_user_id:
        raise RuntimeError(
            "d089 downgrade aborted: legacy credential holder user no longer exists "
            "(dalton_credential_holder.holder_user_id is NULL after member removal). "
            "Team credentials cannot be moved back automatically; inspect "
            "user_api_keys/user_oauth_tokens under COMPANY_SYSTEM_USER_ID and migrate manually."
        )
    if holder_user_id == COMPANY_SYSTEM_USER_ID:
        _restore_holder_fk_restrict(conn)
        logger.info(
            "[d089] downgrade no-op: holder_user_id=%r", holder_user_id
        )
        return

    holder_user_exists = conn.execute(
        sa.text("SELECT 1 FROM users WHERE user_id = :holder_id FOR SHARE"),
        {"holder_id": holder_user_id},
    ).scalar()
    if not holder_user_exists:
        raise RuntimeError(
            f"d089 downgrade aborted: legacy credential holder user {holder_user_id!r} "
            "no longer exists in users. Team credentials cannot be moved back automatically; "
            "inspect COMPANY_SYSTEM_USER_ID rows and migrate manually."
        )

    # Refuse downgrade if the legacy holder already owns ANY personal credential rows
    # (except CLAUDE_CODE_PROVIDER), even for providers absent from team credentials.
    holder_personal_keys = sorted(
        str(r[0])
        for r in conn.execute(
            sa.text(
                "SELECT provider FROM user_api_keys "
                "WHERE user_id = :holder_id ORDER BY provider FOR UPDATE"
            ),
            {"holder_id": holder_user_id},
        ).fetchall()
        if r and r[0]
    )
    holder_personal_oauth = sorted(
        str(r[0])
        for r in conn.execute(
            sa.text(
                "SELECT provider FROM user_oauth_tokens "
                "WHERE user_id = :holder_id AND provider <> :excluded "
                "ORDER BY provider FOR UPDATE"
            ),
            {"holder_id": holder_user_id, "excluded": CLAUDE_CODE_PROVIDER},
        ).fetchall()
        if r and r[0]
    )
    if holder_personal_keys or holder_personal_oauth:
        parts: list[str] = []
        if holder_personal_keys:
            parts.append(f"user_api_keys={holder_personal_keys}")
        if holder_personal_oauth:
            parts.append(f"user_oauth_tokens={holder_personal_oauth}")
        raise RuntimeError(
            f"d089 downgrade aborted: legacy holder {holder_user_id!r} already has personal "
            f"credential row(s) ({', '.join(parts)}). Moving team rows back would mix personal "
            "and team credentials. Back up or remove those personal rows manually, then re-run "
            "alembic downgrade."
        )

    # 1. Move user_api_keys back to legacy holder (aborting on conflict).
    team_api_keys_count = _move_user_api_keys(
        conn,
        src_user_id=COMPANY_SYSTEM_USER_ID,
        dst_user_id=holder_user_id,
        direction="downgrade",
    )

    # 2. Move user_oauth_tokens (excluding CLAUDE_CODE_PROVIDER) back to legacy holder.
    team_oauth_count = _move_user_oauth_tokens(
        conn,
        src_user_id=COMPANY_SYSTEM_USER_ID,
        dst_user_id=holder_user_id,
        direction="downgrade",
    )

    # 3. Restore users.byok_enabled verbatim: team -> holder, pre-migration value -> team.
    user_byok_rows = conn.execute(
        sa.text(
            "SELECT user_id, byok_enabled FROM users "
            "WHERE user_id IN (:holder_id, :team_id) ORDER BY user_id FOR UPDATE"
        ),
        {"holder_id": holder_user_id, "team_id": COMPANY_SYSTEM_USER_ID},
    ).fetchall()
    byok_map = {str(r[0]): bool(r[1]) for r in user_byok_rows}
    team_byok = byok_map.get(COMPANY_SYSTEM_USER_ID, False)

    has_pre_col = bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' "
                "AND table_name = 'dalton_credential_holder' "
                "AND column_name = 'pre_d089_team_byok_enabled'"
            )
        ).scalar()
    )
    prev_team_byok = False
    if has_pre_col:
        pre_row = conn.execute(
            sa.text(
                "SELECT pre_d089_team_byok_enabled FROM dalton_credential_holder "
                "WHERE singleton_id = 1 FOR UPDATE"
            )
        ).fetchone()
        if pre_row is not None and pre_row[0] is not None:
            prev_team_byok = bool(pre_row[0])

    conn.execute(
        sa.text(
            "UPDATE users SET byok_enabled = :val, updated_at = NOW() "
            "WHERE user_id = :holder_id"
        ),
        {"val": team_byok, "holder_id": holder_user_id},
    )
    conn.execute(
        sa.text(
            "UPDATE users SET byok_enabled = :val, updated_at = NOW() "
            "WHERE user_id = :team_id"
        ),
        {"val": prev_team_byok, "team_id": COMPANY_SYSTEM_USER_ID},
    )
    if has_pre_col:
        conn.execute(
            sa.text(
                "ALTER TABLE dalton_credential_holder "
                "DROP COLUMN IF EXISTS pre_d089_team_byok_enabled"
            )
        )

    # 4. Move dalton_team_base_url_classes back to holder (source wins on conflict).
    url_classes_restored = _move_team_base_url_classes(
        conn, src_user_id=COMPANY_SYSTEM_USER_ID, dst_user_id=holder_user_id
    )

    # 5. Restore NOT NULL + ON DELETE RESTRICT FK on dalton_credential_holder.
    _restore_holder_fk_restrict(conn)

    logger.info(
        "[d089] downgrade complete: team=%s -> holder=%s api_keys=%d oauth=%d "
        "byok_restored=%s url_classes=%d (catalog provider variants intentionally retained)",
        COMPANY_SYSTEM_USER_ID,
        holder_user_id,
        team_api_keys_count,
        team_oauth_count,
        team_byok,
        url_classes_restored,
    )
