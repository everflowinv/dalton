"""Internal members register company-wiki aliases while ingesting, without an admin.

The aliases live in `<audit_dir>/wiki_aliases.json` beside the ingest audit;
`config.json` stays read-only and always wins, unknown non-ASCII names and bare
numeric tickers return `needs_alias` with `existing_targets`, and an alias that
already points at another target is refused before anything is written.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app
from src.dalton.research_host.wiki_store import CompanyWikiConnector, OpenWikiStore

_REAL_CLI_PATH = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "dalton"
    / "research_runtime"
    / "skills"
    / "company-wiki"
    / "scripts"
    / "company_wiki_cli.py"
)


def _install_test_skill(code_root: Path, aliases: dict[str, Any]) -> Path:
    skill_dir = code_root / "skills" / "company-wiki"
    scripts_dir = skill_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_REAL_CLI_PATH.parents[3] / "research_roots.py", code_root / "research_roots.py")
    shutil.copyfile(_REAL_CLI_PATH, scripts_dir / "company_wiki_cli.py")
    cfg_path = skill_dir / "config.json"
    cfg_path.write_text(
        json.dumps({"wiki_dir": "wiki", "aliases": aliases}, ensure_ascii=False),
        encoding="utf-8",
    )
    return cfg_path


def _make_test_store(tmp_path: Path, *, extra_aliases: dict[str, Any] | None = None) -> OpenWikiStore:
    """Create an isolated `OpenWikiStore` with its own `company_wiki_cli.py`, `config.json`, and target dirs."""
    data_root = tmp_path / "wiki_home"
    code_root = tmp_path / "wiki_code"
    aliases: dict[str, Any] = {
        "腾讯": "TENCENT",
        "00700": "TENCENT",
        "0700.hk": "TENCENT",
        "affirm": "AFRM",
    }
    if extra_aliases:
        aliases.update(extra_aliases)
    _install_test_skill(code_root, aliases)
    (data_root / "wiki" / "companies" / "NVDA").mkdir(parents=True, exist_ok=True)
    (data_root / "wiki" / "companies" / "TENCENT").mkdir(parents=True, exist_ok=True)
    (data_root / "wiki" / "sectors" / "us-semiconductor").mkdir(parents=True, exist_ok=True)
    audit_file = tmp_path / "var" / "dalton" / "wiki_ingest_audit.jsonl"
    return OpenWikiStore(data_root, audit_file=audit_file, code_root=code_root)


_BODIES = {
    1: "东方雨虹三季报交流会：沥青成本上行，零售渠道占比提升，海外收入增长较快。",
    2: "专家访谈：防水材料行业价格战缓和，头部厂商提价落地，工程端回款仍偏慢。",
    3: "管理层交流：民建渠道下沉、经销商数量与库存周转、资产减值的计提口径。",
    4: "行业调研：人形机器人灵巧手与丝杠环节国产替代提速。",
}


def _req(
    target: str,
    *,
    dry_run: bool,
    aliases: list[str] | Any = None,
    n: int = 1,
    target_type: str = "company",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "target_type": target_type,
        "target": target,
        "content_type": "管理层会议纪要",
        "date": "2026-10-28",
        "content": _BODIES[n],
        "ingested_by": {"user_id": "u-1", "email": "u1@dalton.test"},
        "ingested_via": {"workspace_id": "ws-1", "thread_id": "th-1"},
        "dry_run": dry_run,
    }
    if not dry_run:
        body["request_id"] = f"req-alias-{target_type}-{n}"
    if aliases is not None:
        body["aliases"] = aliases
    return body


def _config_text(store: OpenWikiStore) -> str:
    assert store.code_root is not None
    return (store.code_root / "skills" / "company-wiki" / "config.json").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_aliases_registered_on_write_then_resolve_directly(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    (store.wiki_dir / "companies" / "YUHONG").mkdir(parents=True)
    cfg_before = _config_text(store)

    # Preview names what would be registered and writes nothing.
    code, res = await store.ingest(
        _req("YUHONG", dry_run=True, aliases=["002271.SZ", "东方雨虹", "YUHONG"])
    )
    assert code == 200
    assert res["status"] == "preview"
    assert res["aliases_to_add"] == ["002271.SZ", "东方雨虹"]
    assert not store._wiki_alias_file().exists()

    code, res = await store.ingest(
        _req("YUHONG", dry_run=False, aliases=["002271.SZ", "东方雨虹"])
    )
    assert code == 200
    assert res["ok"] is True
    assert res["aliases_added"] == ["002271.SZ", "东方雨虹"]
    assert res["aliases_not_added"] == []

    alias_data = json.loads(store._wiki_alias_file().read_text(encoding="utf-8"))
    assert store._wiki_alias_file() == store.audit_file.parent / "wiki_aliases.json"
    assert alias_data["company"]["002271.sz"]["slug"] == "YUHONG"
    assert alias_data["company"]["东方雨虹"]["added_by"]["user_id"] == "u-1"
    # config.json is never written.
    assert _config_text(store) == cfg_before

    # Next time the Chinese name and the ticker resolve straight to the directory.
    for name in ("东方雨虹", "002271.sz"):
        code, res = await store.ingest(_req(name, dry_run=True, n=2))
        assert code == 200, res
        assert res["target"] == "YUHONG"
        assert res["is_existing_slug"] is True

    audit = [
        json.loads(line)
        for line in store.audit_file.read_text(encoding="utf-8").splitlines()
    ]
    assert any(e.get("status") == "aliases_added" for e in audit)


@pytest.mark.asyncio
async def test_alias_pointing_elsewhere_is_refused_before_writing(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    yuhong_dir = store.wiki_dir / "companies" / "YUHONG"
    yuhong_dir.mkdir(parents=True)

    # "腾讯" is a config.json alias of TENCENT; "NVDA" is another directory.
    for taken in ("腾讯", "NVDA"):
        code, res = await store.ingest(
            _req("YUHONG", dry_run=False, aliases=["002271.SZ", taken])
        )
        assert code == 409
        assert res["error_code"] == "alias_conflict"
        assert res["alias"] == taken
    assert list(yuhong_dir.glob("*.md")) == []
    assert not store.wiki_db.exists()
    assert not store._wiki_alias_file().exists()


@pytest.mark.asyncio
async def test_failed_write_registers_no_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_test_store(tmp_path)
    (store.wiki_dir / "companies" / "YUHONG").mkdir(parents=True)

    # 1. Pre-write validation failure (secret detected) registers no alias.
    bad_req = _req("YUHONG", dry_run=False, aliases=["002271.SZ"])
    bad_req["content"] = "Leaked key sk-proj-1234567890abcdefghijklmnop"
    code, res = await store.ingest(bad_req)
    assert code == 400
    assert res["ok"] is False
    assert not store._wiki_alias_file().exists()

    # 2. Mid-transaction write failure rolls back and registers no alias.
    real_cli = store._load_company_wiki_cli()
    assert real_cli is not None
    fake_cli = create_autospec(real_cli)
    fake_cli.CONFIG_PATH = real_cli.CONFIG_PATH
    fake_cli.load_config.side_effect = real_cli.load_config
    fake_cli.chunk_text.side_effect = real_cli.chunk_text
    fake_cli.insert_document_and_chunks.side_effect = sqlite3.OperationalError(
        "simulated db failure"
    )
    monkeypatch.setattr(store, "_cli_module", fake_cli)

    with pytest.raises(sqlite3.OperationalError, match="simulated db failure"):
        await store.ingest(_req("YUHONG", dry_run=False, aliases=["002271.SZ"]))

    fake_cli.insert_document_and_chunks.assert_called_once()
    assert not store._wiki_alias_file().exists()
    code, res = await store.ingest(_req("002271.SZ", dry_run=True, n=3))
    assert code == 400
    assert res["status"] == "needs_alias"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [["../etc"], ["a/b"], [""], ["x" * 61], ["ok\nnext"], "002271.SZ", [f"A{i}" for i in range(11)]],
)
async def test_malformed_aliases_are_rejected(tmp_path: Path, bad: Any) -> None:
    store = _make_test_store(tmp_path)
    code, res = await store.ingest(_req("NVDA", dry_run=True, aliases=bad))
    assert code == 400
    assert res["error_code"] in ("invalid_alias", "invalid_aliases")


@pytest.mark.asyncio
async def test_corrupted_store_fails_closed_and_is_not_overwritten(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    path = store._wiki_alias_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert store._save_wiki_aliases("company", "YUHONG", ["002271.SZ"], {"user_id": "u-1"}) == []
    assert path.read_text(encoding="utf-8") == "{not json"
    # A registered English alias must not silently become a new directory while
    # the store cannot be read: ingest fails closed with 503 instead.
    code, res = await store.ingest(_req("ORIENTAL", dry_run=True))
    assert code == 503
    assert res["error_code"] == "alias_store_unreadable"


def test_save_skips_alias_that_became_a_directory(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    # Another write created company ACME after this request's alias check.
    (store.wiki_dir / "companies" / "ACME").mkdir(parents=True)
    written = store._save_wiki_aliases(
        "company", "YUHONG", ["ACME", "东方雨虹"], {"user_id": "u-1"}
    )
    assert written == ["东方雨虹"]
    assert "acme" not in store._read_wiki_aliases("company")


@pytest.mark.asyncio
async def test_concurrent_writes_cannot_both_claim_one_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_test_store(tmp_path)
    for slug in ("YUHONG", "KEDA"):
        (store.wiki_dir / "companies" / slug).mkdir(parents=True)

    started = threading.Event()
    release = threading.Event()
    orig_append = store._append_audit
    written_targets: list[str] = []

    def _blocking_append(entry: dict[str, Any]) -> None:
        if entry.get("status") == "ingested":
            written_targets.append(str(entry.get("target") or ""))
            started.set()
            release.wait(timeout=5.0)
        orig_append(entry)

    monkeypatch.setattr(
        store,
        "_append_audit",
        create_autospec(store._append_audit, side_effect=_blocking_append),
    )

    first = asyncio.create_task(
        store.ingest(_req("YUHONG", dry_run=False, aliases=["东方"], n=1))
    )
    await asyncio.to_thread(started.wait, 5.0)
    second = asyncio.create_task(
        store.ingest(_req("KEDA", dry_run=False, aliases=["东方"], n=2))
    )
    await asyncio.sleep(0.05)
    release.set()
    (code1, res1), (code2, res2) = await asyncio.gather(first, second)

    assert code1 == 200 and res1["aliases_added"] == ["东方"]
    # The second write runs under `_write_lock` after the first commits, sees
    # the alias is already claimed, and fails before writing anything for KEDA.
    assert code2 == 409 and res2["error_code"] == "alias_conflict"
    assert written_targets == ["YUHONG"]
    assert list((store.wiki_dir / "companies" / "KEDA").glob("*.md")) == []
    assert store._read_wiki_aliases("company")["东方"] == "YUHONG"


@pytest.mark.asyncio
async def test_retry_with_aliases_registers_them_on_idempotent_replay(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    (store.wiki_dir / "companies" / "YUHONG").mkdir(parents=True)

    code, res = await store.ingest(_req("YUHONG", dry_run=False))
    assert code == 200 and res["status"] == "ingested"

    code, res = await store.ingest(_req("YUHONG", dry_run=False, aliases=["东方雨虹"]))
    assert code == 200
    assert res["idempotent_replay"] is True
    assert res["aliases_added"] == ["东方雨虹"]
    assert store._read_wiki_aliases("company")["东方雨虹"] == "YUHONG"


@pytest.mark.asyncio
async def test_idempotent_replay_with_mismatched_target_registers_no_alias(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    (store.wiki_dir / "companies" / "YUHONG").mkdir(parents=True)

    r1 = {**_req("YUHONG", dry_run=False), "request_id": "req-mismatch-1"}
    code, res = await store.ingest(r1)
    assert code == 200 and res["status"] == "ingested"

    # Replay same request_id with target_type=sector + a new alias -> replay returned as-is, no alias registered
    r2 = {
        **_req("china-robotics", dry_run=False, target_type="sector", aliases=["东方雨虹"]),
        "request_id": "req-mismatch-1",
    }
    code, res = await store.ingest(r2)
    assert code == 200
    assert res["idempotent_replay"] is True
    assert res["target_type"] == "company"
    assert res["target"] == "YUHONG"
    assert "aliases_added" not in res
    assert not store._wiki_alias_file().exists()


@pytest.mark.asyncio
async def test_target_resolution_order_needs_alias_and_per_type_isolation(tmp_path: Path) -> None:
    store = _make_test_store(tmp_path)
    (store.wiki_dir / "companies" / "YUHONG").mkdir(parents=True)
    cfg_before = _config_text(store)

    # New valid uppercase company slug -> passes
    code, res = await store.ingest(_req("UNITREE", dry_run=True))
    assert code == 200
    assert res["ok"] is True
    assert res["target"] == "UNITREE"
    assert res["is_existing_slug"] is False

    # Existing config.json aliases ("腾讯", "00700", "0700.hk" -> "TENCENT"; "affirm" -> "AFRM")
    for raw_name, expected, expected_existing in (
        ("腾讯", "TENCENT", True),
        ("00700", "TENCENT", True),
        ("0700.hk", "TENCENT", True),
        ("affirm", "AFRM", False),
    ):
        code, res = await store.ingest(_req(raw_name, dry_run=True))
        assert code == 200, res
        assert res["target"] == expected
        assert res["is_existing_slug"] is expected_existing

    # config.json wins over wiki_aliases.json when both map the same key
    store._wiki_alias_file().parent.mkdir(parents=True, exist_ok=True)
    store._wiki_alias_file().write_text(
        json.dumps(
            {"company": {"affirm": {"alias": "affirm", "slug": "WRONGCO"}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, res = await store.ingest(_req("affirm", dry_run=True))
    assert code == 200 and res["target"] == "AFRM"

    # Case-insensitive existing directory match ("nvda" -> "NVDA")
    code, res = await store.ingest(_req("nvda", dry_run=True))
    assert code == 200
    assert res["target"] == "NVDA"
    assert res["is_existing_slug"] is True

    # Unmapped Chinese / A-share / HK names -> needs_alias with existing_targets
    for unmapped in ("宇树科技", "600519.SH", "09988.HK", "SH600519", "002271.SZ"):
        code, res = await store.ingest(_req(unmapped, dry_run=True))
        assert code == 400
        assert res["ok"] is False
        assert res["status"] == "needs_alias"
        assert res["error_code"] == "needs_alias"
        assert res["needs_alias"] is True
        assert "YUHONG" in res["existing_targets"]
        assert "existing_targets" in res["hint"]

    # Pure numeric ticker -> needs_alias (numeric_ticker_rejected)
    code, res = await store.ingest(_req("600519", dry_run=True))
    assert code == 400
    assert res["ok"] is False
    assert res["status"] == "needs_alias"
    assert res["error_code"] == "numeric_ticker_rejected"
    assert res["needs_alias"] is True
    assert "YUHONG" in res["existing_targets"]

    # Reserved temp* -> rejected
    code, res = await store.ingest(_req("TEMP-CO", dry_run=True))
    assert code == 400
    assert res["ok"] is False
    assert res["error_code"] == "reserved_slug"

    # New-directory slug rules: invalid company/sector slugs -> invalid_slug (no silent normalisation)
    for bad_company in ("ACME INC", "bad_company!", "lowercase"):
        code, res = await store.ingest(_req(bad_company, dry_run=True))
        assert code == 400, bad_company
        assert res["ok"] is False
        assert res["status"] == "invalid_slug"
        assert res["error_code"] == "invalid_slug"

    code, res = await store.ingest(_req("CHINA-ROBOTICS", dry_run=True, target_type="sector", n=4))
    assert code == 400
    assert res["status"] == "invalid_slug"
    assert res["error_code"] == "invalid_slug"

    # Config aliases mapped to invalid/reserved targets (e.g. ".TEMP-CO", "TEMP-CO") are refused
    bad_alias_store = _make_test_store(
        tmp_path / "bad_cfg_aliases",
        extra_aliases={"sneaky": ".TEMP-CO", "direct-temp": "TEMP-CO"},
    )
    code, res = await bad_alias_store.ingest(_req("sneaky", dry_run=True))
    assert code == 400
    assert res["ok"] is False
    assert res["status"] == "invalid_slug"
    assert res["error_code"] == "invalid_slug"

    code, res = await bad_alias_store.ingest(_req("direct-temp", dry_run=True))
    assert code == 400
    assert res["ok"] is False
    assert res["error_code"] == "reserved_slug"

    # Sector target type: unmapped Chinese sector lists existing sectors, not companies
    code, res = await store.ingest(_req("人形机器人", dry_run=True, target_type="sector", n=4))
    assert code == 400
    assert res["status"] == "needs_alias"
    assert "us-semiconductor" in res["existing_targets"]
    assert "YUHONG" not in res["existing_targets"]

    # Registering a sector alias stays isolated to `sector` and does not resolve for `company`
    code, res = await store.ingest(
        _req("china-robotics", dry_run=False, aliases=["人形机器人"], target_type="sector", n=4)
    )
    assert code == 200
    assert res["aliases_added"] == ["人形机器人"]

    code, res = await store.ingest(_req("人形机器人", dry_run=True, target_type="sector", n=2))
    assert code == 200 and res["target"] == "china-robotics" and res["is_existing_slug"] is True

    code, res = await store.ingest(_req("人形机器人", dry_run=True, target_type="company", n=2))
    assert code == 400 and res["status"] == "needs_alias"

    assert _config_text(store) == cfg_before


@pytest.mark.asyncio
async def test_research_host_ingest_endpoint_and_connector_roundtrip(tmp_path: Path) -> None:
    data_root = tmp_path / "host_data"
    code_root = tmp_path / "host_code"
    _install_test_skill(code_root, {"affirm": "AFRM"})
    (data_root / "wiki" / "companies" / "YUHONG").mkdir(parents=True, exist_ok=True)

    cfg = ResearchHostConfig(
        data_root=data_root,
        code_root=code_root,
        mcp_token="mcp-tok-123",
        admin_token="adm-tok-456",
        wiki_audit_file=tmp_path / "audit" / "wiki_ingest_audit.jsonl",
    )
    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: frozenset({CapabilityId.COMPANY_WIKI}),
    )
    app = create_app(cfg, runtime=rt)
    headers = {"Authorization": "Bearer adm-tok-456"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Unknown Chinese target -> 400 needs_alias
        r_need = await client.post("/ingest/wiki", headers=headers, json=_req("东方雨虹", dry_run=True))
        assert r_need.status_code == 400
        assert r_need.json()["status"] == "needs_alias"
        assert "YUHONG" in r_need.json()["existing_targets"]

        # Write under YUHONG with alias -> 200 + alias registered
        r_write = await client.post(
            "/ingest/wiki",
            headers=headers,
            json=_req("YUHONG", dry_run=False, aliases=["东方雨虹", "002271.SZ"]),
        )
        assert r_write.status_code == 200
        assert r_write.json()["aliases_added"] == ["东方雨虹", "002271.SZ"]

        # Subsequent write via Chinese alias resolves directly to YUHONG
        r_alias = await client.post("/ingest/wiki", headers=headers, json=_req("东方雨虹", dry_run=False, n=2))
        assert r_alias.status_code == 200
        assert r_alias.json()["target"] == "YUHONG"

        # Conflict -> 409
        r_conflict = await client.post(
            "/ingest/wiki",
            headers=headers,
            json=_req("AFRM", dry_run=False, aliases=["东方雨虹"], n=3),
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["error_code"] == "alias_conflict"

    # Ingested notes are readable via CompanyWikiConnector under resolved slug YUHONG
    connector = CompanyWikiConnector(rt.wiki_store)
    search_out = await connector.call_tool(
        "search",
        {"query": "防水材料", "company": "YUHONG"},
        active_caps=frozenset({CapabilityId.COMPANY_WIKI}),
    )
    assert search_out["ok"] is True
    assert search_out["result_count"] == 1
    assert search_out["results"][0]["company"] == "YUHONG"


@pytest.mark.asyncio
async def test_config_reader_uses_cli_loader_and_core_has_no_everflow_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Core install without code_root has no Everflow fallback and no config aliases.
    core_store = OpenWikiStore(tmp_path / "core_home", audit_file=tmp_path / "core_state" / "audit.jsonl")
    assert core_store._load_company_wiki_cli() is None
    assert core_store._load_company_wiki_config() == {}
    code, res = await core_store.ingest(_req("腾讯", dry_run=True))
    assert code == 400 and res["status"] == "needs_alias"

    # Deployment with code_root reads config.json strictly through cli_mod.load_config().
    store = _make_test_store(tmp_path / "deploy")
    real_cli = store._load_company_wiki_cli()
    assert real_cli is not None
    load_spy = create_autospec(real_cli.load_config, side_effect=real_cli.load_config)
    monkeypatch.setattr(real_cli, "load_config", load_spy)

    code, res = await store.ingest(_req("affirm", dry_run=True))
    assert code == 200
    assert res["target"] == "AFRM"
    load_spy.assert_called_once()


@pytest.mark.asyncio
async def test_ingest_company_wiki_tool_forwards_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.dalton.tools import wiki_tools

    monkeypatch.setattr(
        wiki_tools, "get_user_tier", create_autospec(wiki_tools.get_user_tier, return_value="internal")
    )
    monkeypatch.setattr(
        wiki_tools,
        "verify_workspace_access",
        create_autospec(wiki_tools.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )
    monkeypatch.setattr(
        wiki_tools,
        "resolve_user_email",
        create_autospec(wiki_tools.resolve_user_email, return_value="u1@dalton.test"),
    )
    mock_call_bridge = create_autospec(
        wiki_tools.call_bridge_wiki_ingest,
        return_value=(200, {"ok": True, "status": "dry_run", "dry_run": True}),
    )
    monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", mock_call_bridge)

    tool_fn = wiki_tools.build_ingest_company_wiki_tool()
    await tool_fn.ainvoke(
        {
            "target_type": "company",
            "target": "YUHONG",
            "content_type": "管理层会议纪要",
            "date": "2026-10-28",
            "content": "东方雨虹交流会纪要。",
            "aliases": ["002271.SZ", "东方雨虹"],
        },
        config={"configurable": {"user_id": "u-1", "workspace_id": "ws-1", "thread_id": "th-1"}},
    )
    assert mock_call_bridge.call_args.args[0]["aliases"] == ["002271.SZ", "东方雨虹"]


def test_auto_ingest_receipt_keeps_alias_outcome() -> None:
    from src.dalton.tools.ingest_tools import _render_ingest_receipt

    out = json.loads(
        _render_ingest_receipt(
            "wiki",
            {
                "ok": True,
                "status": "ingested",
                "document_id": "wiki:7",
                "target": "YUHONG",
                "aliases_added": ["东方雨虹"],
                "aliases_not_added": ["ACME"],
            },
            True,
            True,
        )
    )
    assert out["aliases_added"] == ["东方雨虹"]
    assert out["aliases_not_added"] == ["ACME"]
