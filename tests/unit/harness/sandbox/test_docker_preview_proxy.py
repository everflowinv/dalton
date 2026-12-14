"""Docker previews through the preview proxy (DALTON-HOOK docker-preview-proxy).

With ``PREVIEW_PROXY_BASE_URL`` set and no ``preview_base_url``, a Docker
preview is the server's own link marked not browser-ready and process-local,
which ``publish`` exchanges for a capability host that stores no fixed
upstream; otherwise the URL is as before.
"""

from __future__ import annotations

from unittest.mock import create_autospec, patch

import pytest
from aiodocker.containers import DockerContainer

from harness.config.core import DockerConfig
from harness.core.sandbox.providers import docker as docker_provider
from harness.core.sandbox.providers.docker import DockerProvider, DockerRuntime
from src.config import env
from src.config.settings import multi_user
from src.server.database.computer import get_computer_for_workspace
from src.server.services import preview_capabilities as caps
from src.server.services import preview_upstreams
from src.server.services.preview_base import preview_base
from src.server.services.preview_capabilities import Upstream
from src.server.services.workspace_manager import WorkspaceManager
from tests.unit.server.services.test_preview_capabilities import cache  # noqa: F401  (fixture)

_PROXY_BASE = "https://preview.example.com"
_PROXY_PORT = 13000


def _inspect(host_port: int) -> dict:
    """A running container's inspect, its proxy port published on *host_port*."""
    bound = [{"HostIp": "127.0.0.1", "HostPort": str(host_port)}]
    return {"NetworkSettings": {"Ports": {f"{_PROXY_PORT}/tcp": bound}}}


def _runtime(
    preview_base_url: str | None = None,
    *,
    published: int = _PROXY_PORT,
    host_port_map: dict[int, int] | None = None,
) -> DockerRuntime:
    container = create_autospec(DockerContainer, instance=True)
    container.show.return_value = _inspect(published)
    return DockerRuntime(
        container,
        runtime_id="docker-test",
        working_dir="/home/workspace",
        proxy_ports=[_PROXY_PORT],
        host_port_map=host_port_map,
        preview_base_url=preview_base_url,
    )


@pytest.fixture(autouse=True)
def _allocated(monkeypatch: pytest.MonkeyPatch):
    """The forwarder setup is the provider's own tests' concern: here the
    port is allocated and the server reaches the host by its Docker name."""
    monkeypatch.setattr(DockerRuntime, "_server_side_host", "http://host.docker.internal")
    with patch.object(
        DockerRuntime, "_allocate_proxy_port", autospec=True, return_value=_PROXY_PORT
    ):
        yield


@pytest.fixture
def proxy_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", _PROXY_BASE)


class TestPreviewUrl:
    @pytest.mark.asyncio
    async def test_without_the_proxy_the_url_is_localhost(self, monkeypatch):
        monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "")
        info = await _runtime().get_preview_url(8080)
        assert info.url == f"http://localhost:{_PROXY_PORT}"
        assert info.browser_ready is True

    @pytest.mark.asyncio
    async def test_with_the_proxy_the_link_is_handed_to_it(self, proxy_set):
        runtime = _runtime()
        info = await runtime.get_preview_url(8080)
        link = await runtime.get_preview_link(8080)
        assert info.url == link.url == f"http://host.docker.internal:{_PROXY_PORT}"
        assert info.browser_ready is False
        assert info.process_local is True
        assert info.auth_headers == {}

    @pytest.mark.asyncio
    async def test_a_container_without_bindings_gives_no_link(self, proxy_set):
        runtime = _runtime()
        runtime._container.show.return_value = {"NetworkSettings": {"Ports": {}}}
        with pytest.raises(RuntimeError):
            await runtime.get_preview_url(13000)

    @pytest.mark.asyncio
    async def test_a_loopback_link_is_process_local(self, proxy_set, monkeypatch):
        monkeypatch.setattr(DockerRuntime, "_server_side_host", "http://localhost")
        info = await _runtime().get_preview_url(8080)
        assert info.url == f"http://localhost:{_PROXY_PORT}"
        assert info.browser_ready is False
        assert info.process_local is True

    @pytest.mark.asyncio
    async def test_a_configured_preview_base_url_is_kept(self, proxy_set):
        info = await _runtime("http://192.168.1.100").get_preview_url(8080)
        assert info.url == f"http://192.168.1.100:{_PROXY_PORT}"
        assert info.browser_ready is True

    @pytest.mark.asyncio
    async def test_publish_mints_a_capability_host(self, cache):  # noqa: F811
        # The ``cache`` fixture sets PREVIEW_PROXY_BASE_URL and fakes Redis.
        url = await _publish(await _runtime().get_preview_url(8080))
        host = url.split("://", 1)[1].split("/", 1)[0]
        port, token = _named(url)
        assert port == 8080
        assert host.startswith(f"8080-{token}.")


async def _publish(info, sandbox_id: str = "sbx-old") -> str:
    return await caps.publish(
        info, sandbox_id=sandbox_id, port=8080, workspace_id="ws-1", expires_in=3600
    )


def _named(url: str) -> tuple[int, str]:
    base = preview_base()
    assert base is not None
    named = base.parse(url.split("://", 1)[1].split("/", 1)[0])
    assert named is not None
    return named


class TestStaleCapability:
    """A capability stores no host port: Docker hands a stopped sandbox's
    host port to the next one, so each request asks the computer's current
    runtime, after its row confirms the sandbox the capability was minted for."""

    @staticmethod
    def _computer(
        monkeypatch,
        *,
        provider_ref: str,
        status: str = "running",
        runtime: DockerRuntime | None = None,
    ):
        rows = create_autospec(
            get_computer_for_workspace,
            return_value={
                "computer_id": "c-1",
                "kind": "docker",
                "status": status,
                "provider_ref": provider_ref,
                "provider_config": None,
            },
        )
        monkeypatch.setattr(preview_upstreams, "get_computer_for_workspace", rows)
        manager = create_autospec(WorkspaceManager, instance=True)
        manager.computer_runtime.return_value.__aenter__.return_value = runtime or _runtime()
        monkeypatch.setattr(
            WorkspaceManager, "get_instance", create_autospec(
                WorkspaceManager.get_instance, return_value=manager
            )
        )
        return manager

    @pytest.mark.asyncio
    async def test_the_capability_stores_no_upstream(self, cache):  # noqa: F811
        _, token = _named(await _publish(await _runtime().get_preview_url(8080)))
        capability = await caps.resolve(token)
        assert capability is not None
        assert capability.upstream is None

    @pytest.mark.asyncio
    async def test_the_running_sandbox_is_dialed_through_its_runtime(
        self, cache, monkeypatch  # noqa: F811
    ):
        _, token = _named(await _publish(await _runtime().get_preview_url(8080)))
        manager = self._computer(monkeypatch, provider_ref="sbx-old")
        capability = await caps.resolve(token)
        upstream = await preview_upstreams.upstream_for(capability)
        assert upstream == Upstream(f"http://host.docker.internal:{_PROXY_PORT}", {})
        manager.computer_runtime.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_restart_elsewhere_is_dialed_at_the_current_binding(
        self, cache, monkeypatch  # noqa: F811
    ):
        _, token = _named(await _publish(await _runtime().get_preview_url(8080)))
        # Another worker stopped and started the same sandbox: Docker gave the
        # old host port to another sandbox and this one a new port, while this
        # worker's cached runtime still holds the old map.
        stale = _runtime(published=40002, host_port_map={_PROXY_PORT: 40001})
        self._computer(monkeypatch, provider_ref="sbx-old", runtime=stale)
        capability = await caps.resolve(token)
        upstream = await preview_upstreams.upstream_for(capability)
        assert upstream == Upstream("http://host.docker.internal:40002", {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "row",
        [
            {"provider_ref": "sbx-new"},
            {"provider_ref": "sbx-old", "status": "stopped"},
        ],
        ids=["port now another sandbox's", "sandbox stopped"],
    )
    async def test_an_old_token_does_not_reach_the_ports_new_owner(
        self, cache, monkeypatch, row  # noqa: F811
    ):
        _, token = _named(await _publish(await _runtime().get_preview_url(8080)))
        # The old sandbox is gone; a new one holds the same host port.
        manager = self._computer(monkeypatch, **row)
        capability = await caps.resolve(token)
        assert capability is not None
        assert await preview_upstreams.upstream_for(capability) is None
        manager.computer_runtime.assert_not_called()


class TestLoopbackWarning:
    def test_the_proxy_silences_the_other_machines_warning(self, proxy_set, monkeypatch):
        from structlog.testing import capture_logs

        monkeypatch.setattr(
            docker_provider, "multi_user", create_autospec(multi_user, return_value=True)
        )
        monkeypatch.setattr(docker_provider, "_LOOPBACK_PREVIEWS_TOLD", set())
        with capture_logs() as logs:
            DockerProvider(DockerConfig(), working_dir="/home/workspace")
        assert [e for e in logs if e["log_level"] == "warning"] == []
