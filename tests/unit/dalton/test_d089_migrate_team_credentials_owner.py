"""Unit tests for Dalton migration d089 (migrate team credentials to COMPANY_SYSTEM_USER_ID).

All test doubles use ``unittest.mock.create_autospec`` to preserve signatures.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any
from unittest.mock import create_autospec

import pytest
from sqlalchemy.engine import Connection, CursorResult

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.llm.egress_policy import TEAM_BASE_URL_CLASSES_PREF_KEY
from src.dalton.migrations.versions import (
    d089_migrate_team_credentials_owner as d089,
)
from src.dalton.services.team_model_catalog.constants import compute_payload_sha256
from src.server.database.oauth_tokens import CLAUDE_CODE_PROVIDER

LEGACY_HOLDER_ID = "user-legacy-holder-1111"


class _InMemoryD088Db:
    """Minimal stateful SQL interpreter covering the exact statements executed by d089."""

    def __init__(self) -> None:
        self.holder_row_present: bool = True
        self.holder_user_id: str | None = LEGACY_HOLDER_ID
        self.holder_fk_on_delete: str = "RESTRICT"
        self.holder_not_null: bool = True
        self.has_pre_byok_col: bool = False
        self.pre_d089_team_byok_enabled: bool | None = None
        self.users: dict[str, dict[str, Any]] = {
            LEGACY_HOLDER_ID: {"byok_enabled": True},
        }
        self.user_api_keys: dict[tuple[str, str], dict[str, Any]] = {}
        self.user_oauth_tokens: dict[tuple[str, str], dict[str, Any]] = {}
        self.user_preferences: dict[str, dict[str, Any]] = {}
        self.catalog: dict[str, Any] = {
            "revision": 2,
            "payload": {"schema": "dalton-team-model-catalog/1"},
            "payload_sha256": "init",
        }
        self.catalog_revisions: list[dict[str, Any]] = []
        self.catalog_creds: dict[str, dict[str, Any]] = {}
        self.executed_op_sql: list[str] = []
        self.executed_sql: list[str] = []

    def _result(
        self,
        *,
        scalar_val: Any = None,
        fetchone_val: Any = None,
        fetchall_val: list[Any] | None = None,
    ) -> Any:
        res = create_autospec(CursorResult, instance=True)
        res.scalar.return_value = scalar_val
        res.fetchone.return_value = fetchone_val
        res.fetchall.return_value = fetchall_val if fetchall_val is not None else []
        return res

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        sql = " ".join(str(stmt).split())
        self.executed_sql.append(sql)
        p = dict(params or {})

        if "to_regclass('public.dalton_credential_holder')" in sql:
            return self._result(scalar_val="dalton_credential_holder")
        if "to_regclass('public.dalton_team_model_catalog')" in sql:
            return self._result(scalar_val="dalton_team_model_catalog")
        if "SELECT holder_user_id FROM dalton_credential_holder" in sql:
            row = (self.holder_user_id,) if self.holder_row_present else None
            return self._result(fetchone_val=row)

        if "ALTER TABLE dalton_credential_holder ALTER COLUMN holder_user_id DROP NOT NULL" in sql:
            self.holder_not_null = False
            return self._result()

        if "ALTER TABLE dalton_credential_holder ALTER COLUMN holder_user_id SET NOT NULL" in sql:
            self.holder_not_null = True
            return self._result()

        if "DO $$" in sql and "pg_constraint" in sql:
            return self._result()

        if "ADD CONSTRAINT dalton_credential_holder_holder_user_id_fkey" in sql:
            if "ON DELETE SET NULL" in sql:
                self.holder_fk_on_delete = "SET NULL"
            elif "ON DELETE RESTRICT" in sql:
                self.holder_fk_on_delete = "RESTRICT"
            return self._result()

        if "SELECT 1 FROM users WHERE user_id = :holder_id FOR SHARE" in sql:
            return self._result(scalar_val=1 if p["holder_id"] in self.users else None)

        if "SELECT provider FROM user_api_keys WHERE user_id = :holder_id ORDER BY provider FOR UPDATE" in sql:
            rows = sorted(
                (prov,)
                for (uid, prov) in self.user_api_keys
                if uid == p["holder_id"]
            )
            return self._result(fetchall_val=rows)

        if "SELECT provider FROM user_oauth_tokens WHERE user_id = :holder_id AND provider <> :excluded ORDER BY provider FOR UPDATE" in sql:
            rows = sorted(
                (prov,)
                for (uid, prov) in self.user_oauth_tokens
                if uid == p["holder_id"] and prov != p["excluded"]
            )
            return self._result(fetchall_val=rows)

        if "ALTER TABLE dalton_credential_holder ADD COLUMN IF NOT EXISTS pre_d089_team_byok_enabled" in sql:
            self.has_pre_byok_col = True
            return self._result()

        if "ALTER TABLE dalton_credential_holder DROP COLUMN IF EXISTS pre_d089_team_byok_enabled" in sql:
            self.has_pre_byok_col = False
            self.pre_d089_team_byok_enabled = None
            return self._result()

        if "information_schema.columns" in sql and "pre_d089_team_byok_enabled" in sql:
            return self._result(scalar_val=1 if self.has_pre_byok_col else None)

        if "SELECT pre_d089_team_byok_enabled FROM dalton_credential_holder" in sql:
            return self._result(fetchone_val=(self.pre_d089_team_byok_enabled,))

        if "UPDATE dalton_credential_holder SET pre_d089_team_byok_enabled" in sql:
            self.pre_d089_team_byok_enabled = bool(p["prev_team_byok"])
            return self._result()

        if sql.startswith("INSERT INTO users "):
            uid = p["team_id"]
            self.users.setdefault(uid, {"byok_enabled": False})
            return self._result()

        if "SELECT model_preference, other_preference FROM user_preferences" in sql:
            pref = self.user_preferences.get(p["holder_id"])
            if pref is None:
                return self._result(fetchone_val=None)
            return self._result(
                fetchone_val=(
                    copy.deepcopy(pref.get("model_preference", {})),
                    copy.deepcopy(pref.get("other_preference", {})),
                )
            )

        if "SELECT revision, payload FROM dalton_team_model_catalog" in sql:
            return self._result(
                fetchone_val=(self.catalog["revision"], copy.deepcopy(self.catalog["payload"]))
            )

        if "SELECT provider, api_key, base_url FROM user_api_keys" in sql:
            slugs = set(p["slugs"])
            rows = sorted(
                (prov, row["api_key"], row["base_url"])
                for (uid, prov), row in self.user_api_keys.items()
                if uid == p["holder_id"] and prov in slugs
            )
            return self._result(fetchall_val=rows)

        if "SELECT provider_slug FROM dalton_catalog_provider_credentials" in sql:
            slugs = set(p["slugs"])
            rows = sorted(
                (slug,) for slug in self.catalog_creds if slug in slugs
            )
            return self._result(fetchall_val=rows)

        if "SELECT encrypted_api_key FROM dalton_catalog_provider_credentials" in sql:
            cred = self.catalog_creds.get(p["slug"])
            return self._result(fetchone_val=(cred["encrypted_api_key"],) if cred else None)

        if sql.startswith("INSERT INTO dalton_catalog_provider_credentials "):
            slug = p["slug"]
            if slug in self.catalog_creds:
                raise RuntimeError(f"UniqueViolation on dalton_catalog_provider_credentials({slug})")
            self.catalog_creds[slug] = {
                "provider_slug": slug,
                "encrypted_api_key": p["enc_key"],
                "bound_base_url": p["bound_url"],
                "canonical_bound_url": p["canonical_url"],
                "key_fingerprint": p["fingerprint"],
                "updated_by": p["updated_by"],
            }
            return self._result()

        if "DELETE FROM user_api_keys WHERE user_id = :holder_id AND provider = :slug" in sql:
            self.user_api_keys.pop((p["holder_id"], p["slug"]), None)
            return self._result()

        if sql.startswith("UPDATE dalton_team_model_catalog SET"):
            self.catalog["revision"] = p["rev"]
            self.catalog["payload"] = json.loads(p["payload"])
            self.catalog["payload_sha256"] = p["sha"]
            return self._result()

        if sql.startswith("INSERT INTO dalton_team_model_catalog_revisions "):
            if not any(r["revision"] == p["rev"] for r in self.catalog_revisions):
                self.catalog_revisions.append(
                    {
                        "revision": p["rev"],
                        "targets": list(p["targets"]),
                        "payload": json.loads(p["payload"]),
                        "payload_sha256": p["sha"],
                        "diff": json.loads(p["diff"]),
                        "actor": p["actor"],
                    }
                )
            return self._result()

        if "UPDATE user_preferences SET model_preference =" in sql:
            self.user_preferences.setdefault(p["holder_id"], {})["model_preference"] = json.loads(
                p["pref"]
            )
            return self._result()

        # user_api_keys lossless move queries
        if "SELECT provider, api_key FROM user_api_keys WHERE user_id = :src_id" in sql:
            rows = sorted(
                (prov, row["api_key"])
                for (uid, prov), row in self.user_api_keys.items()
                if uid == p["src_id"]
            )
            return self._result(fetchall_val=rows)

        if "SELECT provider FROM user_api_keys WHERE user_id = :dst_id AND provider = ANY(:providers)" in sql:
            provs = set(p["providers"])
            rows = sorted(
                (prov,)
                for (uid, prov) in self.user_api_keys
                if uid == p["dst_id"] and prov in provs
            )
            return self._result(fetchall_val=rows)

        if "UPDATE user_api_keys SET user_id = :dst_id WHERE user_id = :src_id" in sql:
            to_move = [
                (prov, row)
                for (uid, prov), row in list(self.user_api_keys.items())
                if uid == p["src_id"]
            ]
            for prov, row in to_move:
                if (p["dst_id"], prov) in self.user_api_keys:
                    raise RuntimeError(f"UniqueViolation on user_api_keys({p['dst_id']}, {prov})")
                del self.user_api_keys[(p["src_id"], prov)]
                self.user_api_keys[(p["dst_id"], prov)] = row
            return self._result()

        if "SELECT provider, api_key FROM user_api_keys WHERE user_id = :dst_id AND provider = ANY(:providers)" in sql:
            provs = set(p["providers"])
            rows = sorted(
                (prov, row["api_key"])
                for (uid, prov), row in self.user_api_keys.items()
                if uid == p["dst_id"] and prov in provs
            )
            return self._result(fetchall_val=rows)

        if "SELECT COUNT(*) FROM user_api_keys WHERE user_id = :src_id" in sql:
            cnt = sum(1 for (uid, _prov) in self.user_api_keys if uid == p["src_id"])
            return self._result(scalar_val=cnt)

        # user_oauth_tokens lossless move queries
        if "SELECT COUNT(*) FROM user_oauth_tokens WHERE user_id = :holder_id AND provider = :excluded" in sql:
            cnt = sum(
                1
                for (uid, prov) in self.user_oauth_tokens
                if uid == p["holder_id"] and prov == p["excluded"]
            )
            return self._result(scalar_val=cnt)

        if "SELECT provider, access_token, refresh_token FROM user_oauth_tokens WHERE user_id = :src_id AND provider <> :excluded" in sql:
            rows = sorted(
                (prov, row["access_token"], row.get("refresh_token", b""))
                for (uid, prov), row in self.user_oauth_tokens.items()
                if uid == p["src_id"] and prov != p["excluded"]
            )
            return self._result(fetchall_val=rows)

        if "SELECT provider FROM user_oauth_tokens WHERE user_id = :dst_id AND provider = ANY(:providers)" in sql:
            provs = set(p["providers"])
            rows = sorted(
                (prov,)
                for (uid, prov) in self.user_oauth_tokens
                if uid == p["dst_id"] and prov in provs
            )
            return self._result(fetchall_val=rows)

        if "UPDATE user_oauth_tokens SET user_id = :dst_id WHERE user_id = :src_id AND provider <> :excluded" in sql:
            to_move = [
                (prov, row)
                for (uid, prov), row in list(self.user_oauth_tokens.items())
                if uid == p["src_id"] and prov != p["excluded"]
            ]
            for prov, row in to_move:
                if (p["dst_id"], prov) in self.user_oauth_tokens:
                    raise RuntimeError(f"UniqueViolation on user_oauth_tokens({p['dst_id']}, {prov})")
                del self.user_oauth_tokens[(p["src_id"], prov)]
                self.user_oauth_tokens[(p["dst_id"], prov)] = row
            return self._result()

        if "SELECT provider, access_token, refresh_token FROM user_oauth_tokens WHERE user_id = :dst_id AND provider = ANY(:providers)" in sql:
            provs = set(p["providers"])
            rows = sorted(
                (prov, row["access_token"], row.get("refresh_token", b""))
                for (uid, prov), row in self.user_oauth_tokens.items()
                if uid == p["dst_id"] and prov in provs
            )
            return self._result(fetchall_val=rows)

        if "SELECT COUNT(*) FROM user_oauth_tokens WHERE user_id = :src_id AND provider <> :excluded" in sql:
            cnt = sum(
                1
                for (uid, prov) in self.user_oauth_tokens
                if uid == p["src_id"] and prov != p["excluded"]
            )
            return self._result(scalar_val=cnt)

        # users.byok_enabled queries
        if "SELECT user_id, byok_enabled FROM users WHERE user_id IN (:holder_id, :team_id)" in sql:
            rows = [
                (uid, bool(self.users[uid].get("byok_enabled", False)))
                for uid in sorted((p["holder_id"], p["team_id"]))
                if uid in self.users
            ]
            return self._result(fetchall_val=rows)

        if "UPDATE users SET byok_enabled = :val" in sql:
            uid = p.get("team_id") or p.get("holder_id")
            self.users.setdefault(uid, {})["byok_enabled"] = bool(p["val"])
            return self._result()

        if "UPDATE users SET byok_enabled = FALSE" in sql:
            uid = p.get("holder_id") or p.get("team_id")
            self.users.setdefault(uid, {})["byok_enabled"] = False
            return self._result()

        if "SELECT other_preference FROM user_preferences WHERE user_id = :uid" in sql:
            pref = self.user_preferences.get(p["uid"])
            if pref is None:
                return self._result(fetchone_val=None)
            return self._result(fetchone_val=(copy.deepcopy(pref.get("other_preference", {})),))

        if sql.startswith("INSERT INTO user_preferences "):
            self.user_preferences.setdefault(
                p["dst_uid"], {"model_preference": {}, "other_preference": {}}
            )
            return self._result()

        if "UPDATE user_preferences SET other_preference =" in sql:
            uid = p.get("uid") or p.get("holder_id")
            self.user_preferences.setdefault(uid, {})["other_preference"] = json.loads(p["pref"])
            return self._result()

        raise AssertionError(f"Unhandled SQL in test double: {sql}")


_ORIG_OP_EXECUTE = d089.op.execute
_ORIG_OP_GET_BIND = d089.op.get_bind


def _wire_d089_op(monkeypatch: pytest.MonkeyPatch, db: _InMemoryD088Db) -> None:
    conn = create_autospec(Connection, instance=True)
    conn.execute.side_effect = db.execute

    def _op_execute(sql: Any, *_args: Any, **_kwargs: Any) -> None:
        db.executed_op_sql.append(str(sql))

    monkeypatch.setattr(d089.op, "execute", create_autospec(_ORIG_OP_EXECUTE, side_effect=_op_execute))
    monkeypatch.setattr(d089.op, "get_bind", create_autospec(_ORIG_OP_GET_BIND, return_value=conn))


def test_d089_revision_metadata() -> None:
    assert d089.revision == "d089"
    assert d089.down_revision == "d088"


def test_d089_upgrade_idempotent_and_downgrade_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    db = _InMemoryD088Db()
    db.user_api_keys[(LEGACY_HOLDER_ID, "openai")] = {
        "api_key": b"enc-openai",
        "base_url": "https://team-oai.example/v1",
    }
    db.user_api_keys[(LEGACY_HOLDER_ID, "anthropic")] = {
        "api_key": b"enc-anthropic",
        "base_url": None,
    }
    db.user_api_keys[(LEGACY_HOLDER_ID, "corp-gw")] = {
        "api_key": b"enc-corp-gw",
        "base_url": "https://corp-gw.internal/v1",
    }
    for prov in ("codex-oauth", "claude-oauth", "antigravity-oauth", "muse-oauth"):
        db.user_oauth_tokens[(LEGACY_HOLDER_ID, prov)] = {
            "access_token": f"enc-{prov}".encode(),
            "refresh_token": f"ref-{prov}".encode(),
        }
    db.user_oauth_tokens[(LEGACY_HOLDER_ID, CLAUDE_CODE_PROVIDER)] = {
        "access_token": b"enc-cli-setup",
        "refresh_token": b"",
    }
    db.user_preferences[LEGACY_HOLDER_ID] = {
        "model_preference": {
            "preferred_model": "gpt-5",
            "custom_providers": [
                {"name": "corp-gw", "parent_provider": "openai", "use_response_api": True}
            ],
            "custom_models": [
                {"name": "corp-gpt4", "provider": "corp-gw", "model_id": "gpt-4o"},
                {"name": "personal-m", "provider": "openai", "model_id": "gpt-5"},
            ],
        },
        "other_preference": {
            TEAM_BASE_URL_CLASSES_PREF_KEY: {"https://team-oai.example/v1": "private"},
            "unrelated_flag": True,
        },
    }
    _wire_d089_op(monkeypatch, db)

    # 1. Upgrade migrates everything cleanly with FOR UPDATE locking and unified sha256
    d089.upgrade()

    assert "SET LOCAL lock_timeout = '5s'" in db.executed_op_sql
    assert any("FOR UPDATE" in q and "user_api_keys" in q for q in db.executed_sql)
    assert any("FOR UPDATE" in q and "user_oauth_tokens" in q for q in db.executed_sql)
    assert not any("ON CONFLICT (user_id, provider) DO NOTHING" in q for q in db.executed_sql)
    assert COMPANY_SYSTEM_USER_ID in db.users
    assert db.users[COMPANY_SYSTEM_USER_ID]["byok_enabled"] is True
    assert db.users[LEGACY_HOLDER_ID]["byok_enabled"] is False

    # Built-in API keys moved with identical ciphertext; custom provider promoted
    assert sorted(db.user_api_keys.keys()) == [
        (COMPANY_SYSTEM_USER_ID, "anthropic"),
        (COMPANY_SYSTEM_USER_ID, "openai"),
    ]
    assert db.user_api_keys[(COMPANY_SYSTEM_USER_ID, "openai")]["api_key"] == b"enc-openai"
    assert db.user_api_keys[(COMPANY_SYSTEM_USER_ID, "anthropic")]["api_key"] == b"enc-anthropic"
    assert "corp-gw" in db.catalog_creds
    assert db.catalog_creds["corp-gw"]["encrypted_api_key"] == b"enc-corp-gw"
    assert db.catalog_creds["corp-gw"]["bound_base_url"] == "https://corp-gw.internal/v1"
    variant = db.catalog["payload"]["providers"]["provider_variants"]["openai"]["corp-gw"]
    assert variant["catalog_defined"] is True
    assert variant["use_response_api"] is True
    assert "corp-gpt4" in db.catalog["payload"]["models"]
    assert db.catalog["revision"] == 3
    assert db.catalog["payload_sha256"] == compute_payload_sha256(db.catalog["payload"])
    assert len(db.catalog_revisions) == 1
    assert db.user_preferences[LEGACY_HOLDER_ID]["model_preference"]["custom_providers"] == []
    assert [
        m["name"]
        for m in db.user_preferences[LEGACY_HOLDER_ID]["model_preference"]["custom_models"]
    ] == ["personal-m"]

    # 4 team OAuth rows moved verbatim; CLAUDE_CODE_PROVIDER preserved on original human holder
    assert sorted(db.user_oauth_tokens.keys()) == [
        (COMPANY_SYSTEM_USER_ID, "antigravity-oauth"),
        (COMPANY_SYSTEM_USER_ID, "claude-oauth"),
        (COMPANY_SYSTEM_USER_ID, "codex-oauth"),
        (COMPANY_SYSTEM_USER_ID, "muse-oauth"),
        (LEGACY_HOLDER_ID, CLAUDE_CODE_PROVIDER),
    ]
    assert db.user_oauth_tokens[(COMPANY_SYSTEM_USER_ID, "codex-oauth")]["access_token"] == b"enc-codex-oauth"

    # team_base_url_classes moved; unrelated preferences preserved
    assert (
        db.user_preferences[COMPANY_SYSTEM_USER_ID]["other_preference"][
            TEAM_BASE_URL_CLASSES_PREF_KEY
        ]
        == {"https://team-oai.example/v1": "private"}
    )
    assert TEAM_BASE_URL_CLASSES_PREF_KEY not in db.user_preferences[LEGACY_HOLDER_ID]["other_preference"]
    assert db.user_preferences[LEGACY_HOLDER_ID]["other_preference"]["unrelated_flag"] is True
    assert "api_keys=2 oauth=4 preserved_cli=1" in caplog.text

    # 2. Idempotent re-run produces zero changes and preserves team byok_enabled=True
    d089.upgrade()
    assert db.catalog["revision"] == 3
    assert len(db.catalog_revisions) == 1
    assert db.users[COMPANY_SYSTEM_USER_ID]["byok_enabled"] is True

    # 3. Downgrade restores migrated rows & ciphertexts back to legacy holder verbatim
    db.executed_op_sql.clear()
    d089.downgrade()
    assert "SET LOCAL lock_timeout = '5s'" in db.executed_op_sql
    assert sorted(db.user_api_keys.keys()) == [
        (LEGACY_HOLDER_ID, "anthropic"),
        (LEGACY_HOLDER_ID, "openai"),
    ]
    assert db.user_api_keys[(LEGACY_HOLDER_ID, "openai")]["api_key"] == b"enc-openai"
    assert sorted(db.user_oauth_tokens.keys()) == [
        (LEGACY_HOLDER_ID, "antigravity-oauth"),
        (LEGACY_HOLDER_ID, CLAUDE_CODE_PROVIDER),
        (LEGACY_HOLDER_ID, "claude-oauth"),
        (LEGACY_HOLDER_ID, "codex-oauth"),
        (LEGACY_HOLDER_ID, "muse-oauth"),
    ]
    assert db.user_oauth_tokens[(LEGACY_HOLDER_ID, "codex-oauth")]["access_token"] == b"enc-codex-oauth"
    assert db.users[LEGACY_HOLDER_ID]["byok_enabled"] is True
    assert db.users[COMPANY_SYSTEM_USER_ID]["byok_enabled"] is False
    assert (
        db.user_preferences[LEGACY_HOLDER_ID]["other_preference"][
            TEAM_BASE_URL_CLASSES_PREF_KEY
        ]
        == {"https://team-oai.example/v1": "private"}
    )
    assert TEAM_BASE_URL_CLASSES_PREF_KEY not in db.user_preferences[COMPANY_SYSTEM_USER_ID]["other_preference"]
    # Promoted catalog variant intentionally retained on downgrade
    assert "corp-gw" in db.catalog_creds


def test_d089_aborts_on_api_key_oauth_and_catalog_cred_conflicts_without_dropping_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #2: destination conflicts abort with clear provider names & remediation; zero rows dropped."""
    # A. API key conflict on upgrade
    db_key = _InMemoryD088Db()
    db_key.user_api_keys[(LEGACY_HOLDER_ID, "openai")] = {"api_key": b"holder-key", "base_url": None}
    db_key.user_api_keys[(COMPANY_SYSTEM_USER_ID, "openai")] = {"api_key": b"team-existing-key", "base_url": None}
    _wire_d089_op(monkeypatch, db_key)
    with pytest.raises(RuntimeError, match=r"user_api_keys conflict.*openai"):
        d089.upgrade()
    # Neither row was dropped or overwritten
    assert db_key.user_api_keys[(LEGACY_HOLDER_ID, "openai")]["api_key"] == b"holder-key"
    assert db_key.user_api_keys[(COMPANY_SYSTEM_USER_ID, "openai")]["api_key"] == b"team-existing-key"

    # B. OAuth token conflict on upgrade
    db_oauth = _InMemoryD088Db()
    db_oauth.user_oauth_tokens[(LEGACY_HOLDER_ID, "codex-oauth")] = {
        "access_token": b"holder-tok",
        "refresh_token": b"holder-ref",
    }
    db_oauth.user_oauth_tokens[(COMPANY_SYSTEM_USER_ID, "codex-oauth")] = {
        "access_token": b"team-tok",
        "refresh_token": b"team-ref",
    }
    _wire_d089_op(monkeypatch, db_oauth)
    with pytest.raises(RuntimeError, match=r"user_oauth_tokens conflict.*codex-oauth"):
        d089.upgrade()
    assert db_oauth.user_oauth_tokens[(LEGACY_HOLDER_ID, "codex-oauth")]["access_token"] == b"holder-tok"
    assert db_oauth.user_oauth_tokens[(COMPANY_SYSTEM_USER_ID, "codex-oauth")]["access_token"] == b"team-tok"

    # C. Catalog provider credential conflict on upgrade
    db_cat = _InMemoryD088Db()
    db_cat.user_api_keys[(LEGACY_HOLDER_ID, "corp-gw")] = {
        "api_key": b"holder-corp",
        "base_url": "https://corp-gw.internal/v1",
    }
    db_cat.catalog_creds["corp-gw"] = {"encrypted_api_key": b"existing-catalog-corp"}
    db_cat.user_preferences[LEGACY_HOLDER_ID] = {
        "model_preference": {
            "custom_providers": [{"name": "corp-gw", "parent_provider": "openai"}],
        },
        "other_preference": {},
    }
    _wire_d089_op(monkeypatch, db_cat)
    with pytest.raises(RuntimeError, match=r"dalton_catalog_provider_credentials.*corp-gw"):
        d089.upgrade()
    assert db_cat.user_api_keys[(LEGACY_HOLDER_ID, "corp-gw")]["api_key"] == b"holder-corp"
    assert db_cat.catalog_creds["corp-gw"]["encrypted_api_key"] == b"existing-catalog-corp"

    # D. API key conflict on downgrade (holder added personal key after upgrade)
    db_down = _InMemoryD088Db()
    db_down.user_api_keys[(COMPANY_SYSTEM_USER_ID, "openai")] = {"api_key": b"team-key", "base_url": None}
    db_down.user_api_keys[(LEGACY_HOLDER_ID, "openai")] = {"api_key": b"personal-key", "base_url": None}
    _wire_d089_op(monkeypatch, db_down)
    with pytest.raises(RuntimeError, match=r"downgrade aborted.*user_api_keys.*openai"):
        d089.downgrade()
    assert db_down.user_api_keys[(COMPANY_SYSTEM_USER_ID, "openai")]["api_key"] == b"team-key"
    assert db_down.user_api_keys[(LEGACY_HOLDER_ID, "openai")]["api_key"] == b"personal-key"


def test_d089_preserves_byok_enabled_verbatim_and_source_wins_base_url_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #3: BYOK toggle is never forced True just because keys exist; pre-migration team
    BYOK value is restored on downgrade; source URL class wins on merge conflict."""
    db = _InMemoryD088Db()
    db.users[LEGACY_HOLDER_ID] = {"byok_enabled": False}
    db.users[COMPANY_SYSTEM_USER_ID] = {"byok_enabled": True}
    db.user_api_keys[(LEGACY_HOLDER_ID, "openai")] = {
        "api_key": b"enc-openai-disabled",
        "base_url": "https://gw.internal/v1",
    }
    db.user_preferences[LEGACY_HOLDER_ID] = {
        "model_preference": {},
        "other_preference": {
            TEAM_BASE_URL_CLASSES_PREF_KEY: {"https://gw.internal/v1": "private"},
        },
    }
    db.user_preferences[COMPANY_SYSTEM_USER_ID] = {
        "model_preference": {},
        "other_preference": {
            TEAM_BASE_URL_CLASSES_PREF_KEY: {
                "https://gw.internal/v1": "public",
                "https://keep.example/v1": "public",
            },
        },
    }
    _wire_d089_op(monkeypatch, db)

    # Upgrade: holder's byok_enabled=False is carried verbatim (NOT forced True despite having openai key)
    d089.upgrade()
    assert db.users[COMPANY_SYSTEM_USER_ID]["byok_enabled"] is False
    assert db.users[LEGACY_HOLDER_ID]["byok_enabled"] is False
    assert db.pre_d089_team_byok_enabled is True
    # Source URL class ("private") beats stale destination ("public") on key conflict
    assert db.user_preferences[COMPANY_SYSTEM_USER_ID]["other_preference"][
        TEAM_BASE_URL_CLASSES_PREF_KEY
    ] == {
        "https://gw.internal/v1": "private",
        "https://keep.example/v1": "public",
    }

    # Downgrade: team's current False moves back to holder; team's pre-migration True is restored!
    d089.downgrade()
    assert db.users[LEGACY_HOLDER_ID]["byok_enabled"] is False
    assert db.users[COMPANY_SYSTEM_USER_ID]["byok_enabled"] is True


def test_d089_noop_when_holder_row_absent_or_already_company_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for row_present, holder in ((False, None), (True, COMPANY_SYSTEM_USER_ID)):
        db = _InMemoryD088Db()
        db.holder_row_present = row_present
        db.holder_user_id = holder
        _wire_d089_op(monkeypatch, db)
        d089.upgrade()
        assert db.holder_fk_on_delete == "SET NULL"
        assert db.holder_not_null is False
        d089.downgrade()
        assert db.holder_fk_on_delete == "RESTRICT"
        assert db.holder_not_null is True
        assert db.executed_op_sql == [
            "SET LOCAL lock_timeout = '5s'",
            "SET LOCAL lock_timeout = '5s'",
        ]


def test_d089_downgrade_aborts_if_legacy_holder_has_any_personal_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #3: downgrade aborts if the legacy holder owns ANY personal api_key or non-CLI oauth row,
    even when the provider does not overlap with team credentials (claude-code is allowed)."""
    db = _InMemoryD088Db()
    db.user_api_keys[(LEGACY_HOLDER_ID, "openai")] = {
        "api_key": b"enc-team-openai",
        "base_url": None,
    }
    db.user_oauth_tokens[(LEGACY_HOLDER_ID, "codex-oauth")] = {
        "access_token": b"enc-team-codex",
        "refresh_token": b"enc-team-codex-ref",
    }
    db.user_oauth_tokens[(LEGACY_HOLDER_ID, CLAUDE_CODE_PROVIDER)] = {
        "access_token": b"enc-cli-personal",
        "refresh_token": b"",
    }
    _wire_d089_op(monkeypatch, db)
    d089.upgrade()

    # Non-overlapping personal API key on legacy holder -> downgrade MUST abort
    db.user_api_keys[(LEGACY_HOLDER_ID, "deepseek")] = {
        "api_key": b"enc-personal-deepseek",
        "base_url": None,
    }
    with pytest.raises(RuntimeError, match=r"already has personal credential row.*deepseek"):
        d089.downgrade()
    assert (COMPANY_SYSTEM_USER_ID, "openai") in db.user_api_keys

    # Remove personal API key, add non-overlapping personal OAuth row -> downgrade MUST abort
    del db.user_api_keys[(LEGACY_HOLDER_ID, "deepseek")]
    db.user_oauth_tokens[(LEGACY_HOLDER_ID, "claude-oauth")] = {
        "access_token": b"enc-personal-claude",
        "refresh_token": b"enc-personal-claude-ref",
    }
    with pytest.raises(RuntimeError, match=r"already has personal credential row.*claude-oauth"):
        d089.downgrade()
    assert (COMPANY_SYSTEM_USER_ID, "codex-oauth") in db.user_oauth_tokens

    # Removing personal non-CLI OAuth leaves only CLAUDE_CODE_PROVIDER -> downgrade succeeds
    del db.user_oauth_tokens[(LEGACY_HOLDER_ID, "claude-oauth")]
    d089.downgrade()
    assert (LEGACY_HOLDER_ID, "openai") in db.user_api_keys
    assert (LEGACY_HOLDER_ID, "codex-oauth") in db.user_oauth_tokens
    assert (LEGACY_HOLDER_ID, CLAUDE_CODE_PROVIDER) in db.user_oauth_tokens


def test_d089_relaxes_holder_fk_and_downgrade_aborts_when_holder_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #4: upgrade switches dalton_credential_holder FK to ON DELETE SET NULL;
    downgrade aborts with clear message if holder was deleted (NULL or absent from users)."""
    db = _InMemoryD088Db()
    db.user_api_keys[(LEGACY_HOLDER_ID, "openai")] = {
        "api_key": b"enc-openai",
        "base_url": None,
    }
    _wire_d089_op(monkeypatch, db)

    d089.upgrade()
    assert db.holder_not_null is False
    assert db.holder_fk_on_delete == "SET NULL"

    # Simulate deleting the legacy holder user (ON DELETE SET NULL sets holder_user_id = None)
    del db.users[LEGACY_HOLDER_ID]
    db.holder_user_id = None
    with pytest.raises(RuntimeError, match=r"holder_user_id is NULL"):
        d089.downgrade()
    assert (COMPANY_SYSTEM_USER_ID, "openai") in db.user_api_keys

    # Also abort if holder_user_id string still points to a missing users row
    db.holder_user_id = LEGACY_HOLDER_ID
    with pytest.raises(RuntimeError, match=r"no longer exists in users"):
        d089.downgrade()


def test_d089_catalog_migration_aborts_on_model_conflict_and_preserves_use_response_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #5: custom model name collision with team catalog aborts without silent drop;
    use_response_api boolean (both True and False) is preserved verbatim on promoted variants."""
    # 1. Conflict case -> RuntimeError before mutating catalog or credentials
    db_conflict = _InMemoryD088Db()
    db_conflict.catalog["payload"] = {
        "schema": "dalton-team-model-catalog/1",
        "models": {"shared-model": {"provider": "openai", "model_id": "gpt-existing"}},
    }
    db_conflict.user_preferences[LEGACY_HOLDER_ID] = {
        "model_preference": {
            "custom_providers": [
                {
                    "name": "corp-gw",
                    "parent_provider": "openai",
                    "base_url": "https://corp-gw.example/v1",
                }
            ],
            "custom_models": [
                {"name": "shared-model", "provider": "corp-gw", "model_id": "gw-1"}
            ],
        },
        "other_preference": {},
    }
    db_conflict.user_api_keys[(LEGACY_HOLDER_ID, "corp-gw")] = {
        "api_key": b"enc-corp-gw",
        "base_url": "https://corp-gw.example/v1",
    }
    _wire_d089_op(monkeypatch, db_conflict)
    with pytest.raises(RuntimeError, match=r"dalton_team_model_catalog already defines model.*shared-model"):
        d089.upgrade()
    assert "corp-gw" not in db_conflict.catalog_creds
    assert (LEGACY_HOLDER_ID, "corp-gw") in db_conflict.user_api_keys

    # 2. Verbatim use_response_api (True and explicit False)
    db_ok = _InMemoryD088Db()
    db_ok.user_preferences[LEGACY_HOLDER_ID] = {
        "model_preference": {
            "custom_providers": [
                {
                    "name": "gw-resp-true",
                    "parent_provider": "openai",
                    "base_url": "https://true.example/v1",
                    "use_response_api": True,
                },
                {
                    "name": "gw-resp-false",
                    "parent_provider": "openai",
                    "base_url": "https://false.example/v1",
                    "use_response_api": False,
                },
            ],
            "custom_models": [],
        },
        "other_preference": {},
    }
    _wire_d089_op(monkeypatch, db_ok)
    d089.upgrade()
    variants = db_ok.catalog["payload"]["providers"]["provider_variants"]["openai"]
    assert variants["gw-resp-true"]["use_response_api"] is True
    assert variants["gw-resp-false"]["use_response_api"] is False
