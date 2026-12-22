"""Unit tests for client downloads index extension, publish script, edge config, and Core release workflow."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
INDEX_SCRIPT = REPO_ROOT / "desktop" / "scripts" / "make-release-index.mjs"
PUBLISH_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "publish_downloads.sh"
COMPOSE_FILE = REPO_ROOT / "docker-compose.dalton.yml"
CADDYFILE = REPO_ROOT / "deploy" / "dalton" / "Caddyfile"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "deploy_main.sh"
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "dalton-clients-release.yml"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_release_dir(base: Path, version: str, *, include_android: bool = True, byte_seed: str = "") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    seed = byte_seed or version
    (base / f"App-{version}-arm64.dmg").write_bytes(f"mac-arm64-{seed}".encode())
    (base / f"App-{version}-x64.dmg").write_bytes(f"mac-x64-{seed}".encode())
    (base / f"App-{version}-arm64.dmg.blockmap").write_bytes(f"mac-bm-{seed}".encode())
    (base / f"App-{version}-x64.exe").write_bytes(f"win-x64-{seed}".encode())
    (base / f"App-{version}-x64.exe.blockmap").write_bytes(f"win-bm-{seed}".encode())
    (base / "latest-mac.yml").write_text(f"version: {version}\n", encoding="utf-8")
    (base / "latest.yml").write_text(f"version: {version}\n", encoding="utf-8")
    if include_android:
        (base / f"App-{version}.apk").write_bytes(f"apk-{seed}".encode())
    return base


class TestMakeReleaseIndexExtension:
    def test_default_invocation_preserves_upstream_output_shape(self, tmp_path: Path) -> None:
        rel = _make_release_dir(tmp_path / "rel", "1.0.0")
        res = subprocess.run(
            ["node", str(INDEX_SCRIPT), str(rel), "1.0.0"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert (rel / "latest.json").is_file()
        assert (rel / "versions" / "1.0.0.json").is_file()
        data = json.loads((rel / "latest.json").read_text(encoding="utf-8"))
        assert set(data.keys()) == {"version", "commit", "published", "signed", "artifacts"}
        assert "files" not in data
        assert "android" not in data
        assert data["version"] == "1.0.0"
        assert data["artifacts"]["mac-arm64"] == "App-1.0.0-arm64.dmg"
        assert res.returncode == 0

    def test_extended_invocation_adds_file_metadata_and_android_object(self, tmp_path: Path) -> None:
        rel = _make_release_dir(tmp_path / "rel", "1.2.3-rc.1")
        env = os.environ.copy()
        env["BUILD_COMMIT"] = "abc123def"
        subprocess.run(
            ["node", str(INDEX_SCRIPT), str(rel), "1.2.3-rc.1", "--extended"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads((rel / "latest.json").read_text(encoding="utf-8"))
        assert data["version"] == "1.2.3-rc.1"
        assert data["commit"] == "abc123def"
        assert data["files"]["mac-arm64"] == {
            "file": "App-1.2.3-rc.1-arm64.dmg",
            "size": (rel / "App-1.2.3-rc.1-arm64.dmg").stat().st_size,
            "sha256": _sha256(rel / "App-1.2.3-rc.1-arm64.dmg"),
        }
        assert data["files"]["win-x64"] == {
            "file": "App-1.2.3-rc.1-x64.exe",
            "size": (rel / "App-1.2.3-rc.1-x64.exe").stat().st_size,
            "sha256": _sha256(rel / "App-1.2.3-rc.1-x64.exe"),
        }
        assert data["android"] == {
            "versionName": "1.2.3-rc.1",
            "versionCode": 1002003,
            "url": "App-1.2.3-rc.1.apk",
            "size": (rel / "App-1.2.3-rc.1.apk").stat().st_size,
            "sha256": _sha256(rel / "App-1.2.3-rc.1.apk"),
        }
        assert (rel / "versions" / "1.2.3-rc.1.json").read_text(encoding="utf-8") == (
            rel / "latest.json"
        ).read_text(encoding="utf-8")

    def test_extended_allows_android_only_and_rejects_bad_version_or_multiple_apks(
        self, tmp_path: Path
    ) -> None:
        only_apk = tmp_path / "only-apk"
        only_apk.mkdir()
        (only_apk / "App-1.0.0.apk").write_bytes(b"apk-only")

        # Without --extended, upstream refuses empty desktop artifacts.
        res_plain = subprocess.run(
            ["node", str(INDEX_SCRIPT), str(only_apk), "1.0.0"],
            capture_output=True,
            text=True,
        )
        assert res_plain.returncode != 0

        # With --extended, android-only succeeds and derives versionCode = 1*1000000 + 0 + 0.
        res_ext = subprocess.run(
            ["node", str(INDEX_SCRIPT), str(only_apk), "1.0.0", "--extended"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert res_ext.returncode == 0
        data = json.loads((only_apk / "latest.json").read_text(encoding="utf-8"))
        assert data["android"]["url"] == "App-1.0.0.apk"
        assert data["android"]["versionName"] == "1.0.0"
        assert data["android"]["versionCode"] == 1000000

        # Non-semver version fails when deriving Android versionCode.
        res_bad = subprocess.run(
            ["node", str(INDEX_SCRIPT), str(only_apk), "not-semver", "--extended"],
            capture_output=True,
            text=True,
        )
        assert res_bad.returncode != 0

        # Multiple APKs fail.
        (only_apk / "App-1.0.0-extra.apk").write_bytes(b"apk-extra")
        res_dup = subprocess.run(
            ["node", str(INDEX_SCRIPT), str(only_apk), "1.0.0", "--extended"],
            capture_output=True,
            text=True,
        )
        assert res_dup.returncode != 0


class TestPublishDownloadsScript:
    def test_idempotent_republish_and_conflict_rejection(self, tmp_path: Path) -> None:
        dest = tmp_path / "downloads"
        rel1 = _make_release_dir(tmp_path / "rel1", "1.0.0")

        subprocess.run(
            ["bash", str(PUBLISH_SCRIPT), str(rel1), "1.0.0", str(dest)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert (dest / "latest.json").is_file()
        assert (dest / "latest-mac.yml").is_file()
        assert (dest / "latest.yml").is_file()
        assert (dest / "App-1.0.0-arm64.dmg").is_file()
        assert (dest / "App-1.0.0.apk").is_file()

        # Re-publishing identical bytes succeeds.
        res_same = subprocess.run(
            ["bash", str(PUBLISH_SCRIPT), str(rel1), "1.0.0", str(dest)],
            capture_output=True,
            text=True,
        )
        assert res_same.returncode == 0, res_same.stderr

        # Same version & filename with different bytes fails without overwriting existing file.
        rel1_conflict = _make_release_dir(tmp_path / "rel1_conflict", "1.0.0", byte_seed="different")
        before_hash = _sha256(dest / "App-1.0.0-arm64.dmg")
        res_conflict = subprocess.run(
            ["bash", str(PUBLISH_SCRIPT), str(rel1_conflict), "1.0.0", str(dest)],
            capture_output=True,
            text=True,
        )
        assert res_conflict.returncode != 0
        assert "different content" in res_conflict.stderr
        assert _sha256(dest / "App-1.0.0-arm64.dmg") == before_hash

    def test_rejects_filename_without_version_and_non_semver_version(self, tmp_path: Path) -> None:
        dest = tmp_path / "downloads"
        bad = tmp_path / "bad"
        bad.mkdir()
        (bad / "App-latest.dmg").write_bytes(b"dmg")
        res = subprocess.run(
            ["bash", str(PUBLISH_SCRIPT), str(bad), "1.0.0", str(dest)],
            capture_output=True,
            text=True,
        )
        assert res.returncode != 0
        assert "does not contain version" in res.stderr

        for invalid_ver in ("v1.0.0", "1.0", "1.0.0-rc.1"):
            res_ver = subprocess.run(
                ["bash", str(PUBLISH_SCRIPT), str(bad), invalid_ver, str(dest)],
                capture_output=True,
                text=True,
            )
            assert res_ver.returncode != 0
            assert "invalid version" in res_ver.stderr

    def test_older_versions_stay_and_no_staging_is_left(self, tmp_path: Path) -> None:
        dest = tmp_path / "downloads"
        for ver in ("1.0.0", "1.1.0"):
            rel = _make_release_dir(tmp_path / f"rel-{ver}", ver)
            subprocess.run(["bash", str(PUBLISH_SCRIPT), str(rel), ver, str(dest)], capture_output=True, check=True)
        assert (dest / "App-1.0.0-arm64.dmg").is_file()
        assert (dest / "versions" / "1.0.0.json").is_file()
        assert json.loads((dest / "latest.json").read_text(encoding="utf-8"))["version"] == "1.1.0"
        assert not list(tmp_path.glob("downloads.staging.*"))

    def test_atomic_replace_order_puts_latest_json_strictly_last(self, tmp_path: Path) -> None:
        dest = tmp_path / "downloads"
        rel = _make_release_dir(tmp_path / "rel", "2.0.0")
        log_file = tmp_path / "mv.log"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        mv_shim = fake_bin / "mv"
        mv_shim.write_text(
            f"""#!/usr/bin/env bash
printf '%s\\n' "${{@: -2:1}}" >> "{log_file}"
exec /bin/mv "$@"
""",
            encoding="utf-8",
        )
        mv_shim.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"

        subprocess.run(
            ["bash", str(PUBLISH_SCRIPT), str(rel), "2.0.0", str(dest)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

        moved = [Path(line).name for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert moved[-1] == "latest.json"
        yml_indices = [i for i, n in enumerate(moved) if n in ("latest-mac.yml", "latest.yml")]
        payload_indices = [i for i, n in enumerate(moved) if n.startswith("App-2.0.0")]
        version_json_idx = moved.index("2.0.0.json")
        latest_json_idx = moved.index("latest.json")
        assert payload_indices and yml_indices
        assert max(payload_indices) < min(yml_indices)
        assert max(yml_indices) < version_json_idx < latest_json_idx


class _ComposeLoader(yaml.SafeLoader):
    pass


def _compose_tag(loader: yaml.SafeLoader, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_constructor("!reset", _compose_tag)
_ComposeLoader.add_constructor("!override", _compose_tag)


class TestEdgeDownloadsConfig:
    def test_compose_mounts_downloads_read_only_and_deploy_script_accepts_it(self) -> None:
        compose = yaml.load(COMPOSE_FILE.read_text(encoding="utf-8"), Loader=_ComposeLoader)
        edge_volumes = compose["services"]["edge"]["volumes"]
        assert "./var/dalton/downloads:/srv-downloads:ro" in edge_volumes

        res = subprocess.run(
            [
                "bash",
                "-c",
                f'DALTON_DEPLOY_LIB_ONLY=1 source "{DEPLOY_SCRIPT}"; '
                f'REPO_ROOT="{REPO_ROOT}"; '
                f'_validate_edge_standard_mounts "/srv-releases"',
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        assert "/srv-releases" in res.stdout

    def test_deploy_script_creates_host_downloads_dir_before_recreate(self) -> None:
        text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        fn_start = text.index("recreate_edge() {")
        fn_body = text[fn_start : fn_start + 800]
        mkdir_idx = fn_body.index('mkdir -p "${REPO_ROOT}/var/dalton/downloads"')
        up_idx = fn_body.index("docker compose")
        assert mkdir_idx < up_idx

    def test_caddyfile_downloads_route_contract(self) -> None:
        text = CADDYFILE.read_text(encoding="utf-8")
        dl_idx = text.index("@downloads {")
        spa_idx = text.index("@spa_read {")
        assert dl_idx < spa_idx
        dl_block = text[dl_idx:spa_idx]

        assert "method GET HEAD" in dl_block
        assert "path /downloads/*" in dl_block
        assert "uri strip_prefix /downloads" in dl_block
        assert "root * /srv-downloads" in dl_block
        assert "path *.json *.yml" in dl_block
        assert 'Cache-Control "no-cache, no-store, must-revalidate"' in dl_block
        assert 'Cache-Control "public, max-age=31536000, immutable"' in dl_block
        assert "path *.apk" in dl_block
        assert 'Content-Type "application/vnd.android.package-archive"' in dl_block
        assert "file_server" in dl_block
        assert "@downloads_other" in dl_block
        assert "respond 405" in dl_block
        assert text.count("templates {") == 1


class TestCoreClientsReleaseWorkflow:
    def test_workflow_structure_permissions_and_pinned_actions(self) -> None:
        raw = WORKFLOW_FILE.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)

        # Permissions: read-only at top level, write only in release job.
        assert doc["permissions"] == {"contents": "read"}
        for name, job in doc["jobs"].items():
            if name in ("release", "latest"):
                assert job["permissions"] == {"contents": "write"}
            else:
                assert "permissions" not in job or job["permissions"] == {"contents": "read"}

        # Triggered manually with required version input.
        assert "version" in doc[True]["workflow_dispatch"]["inputs"]
        assert doc[True]["workflow_dispatch"]["inputs"]["version"]["required"] is True

        # Every action uses a full 40-char commit SHA.
        for match in re.finditer(r"uses:\s*(\S+)", raw):
            target = match.group(1)
            assert re.search(r"@[0-9a-f]{40}$", target), f"unpinned action: {target}"

        # Inputs are never interpolated directly inside `run:` scripts.
        for job in doc["jobs"].values():
            for step in job.get("steps", []):
                assert "${{ inputs." not in step.get("run", ""), f"unsafe input interpolation in {step}"

        # Expected build scripts, tags, unsigned desktop, JDK 17 + 2-secret Android signing.
        assert "scripts/dalton/clients/build_desktop.sh core mac" in raw
        assert "scripts/dalton/clients/build_desktop.sh core win" in raw
        assert "scripts/dalton/clients/build_android.sh core" in raw
        assert "scripts/dalton/clients/sign_android.sh" in raw
        assert "mobile/android/app/build/outputs/apk/release/app-release-unsigned.apk" in raw
        assert "Dalton-${CLIENT_VERSION}.apk" in raw
        assert "ANDROID_KEYSTORE_PATH_FILE" in raw
        assert "ANDROID_KEYSTORE_PASS_FILE" in raw
        assert "pnpm install --frozen-lockfile" in raw
        assert "find desktop/dist/core " in raw
        assert "java-version: '17'" in raw
        for secret in ("ANDROID_KEYSTORE_BASE64", "ANDROID_KEYSTORE_PASSWORD"):
            assert secret in raw
        for removed in (
            "MAC_CSC_",
            "WIN_CSC_",
            "SIGNED_MAC",
            "SIGNED_WIN",
            "ANDROID_KEY_ALIAS",
            "ANDROID_KEY_PASSWORD",
            "ANDROID_VERSION_NAME",
            "ANDROID_VERSION_CODE",
        ):
            assert removed not in raw, f"should be removed: {removed}"
        assert "Missing required GitHub secret(s) for Android signing" in raw
        assert "client-core-latest" in raw
        assert "client-core-v${VERSION}" in raw
        assert "--extended" in raw
        assert raw.count("--latest=false") == raw.count("gh release create") + raw.count("gh release edit")
