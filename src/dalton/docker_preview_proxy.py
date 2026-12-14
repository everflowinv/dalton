"""Docker previews through the preview proxy.

A Docker sandbox publishes its preview ports on the server's loopback, so the
``http://localhost:<port>`` URL it hands out opens only on the server itself.
When the deployment sets ``PREVIEW_PROXY_BASE_URL`` (and no
``sandbox.docker.preview_base_url``), the Docker provider hands out the
server's own link marked not browser-ready instead, and
``preview_capabilities.publish`` exchanges it for a preview-proxy URL, as it
does for E2B and SSH computers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harness.core.sandbox.providers._docker_network import _port_maps
from harness.core.sandbox.runtime import PreviewInfo
from src.config import env

if TYPE_CHECKING:
    from harness.core.sandbox.providers.docker import DockerRuntime


def uses_preview_proxy(preview_base_url: str | None) -> bool:
    """Whether Docker previews go through the preview proxy: the deployment
    has one and Docker was given no ``preview_base_url`` of its own."""
    return preview_base_url is None and bool(env.PREVIEW_PROXY_BASE_URL)


async def proxied_docker_preview(runtime: DockerRuntime, port: int) -> PreviewInfo | None:
    """The preview for *port* when it goes through the preview proxy, else None.

    Unlike ``preview_capabilities.proxied`` the result is always
    ``process_local``: a capability then stores no fixed upstream and each
    request asks the computer's current runtime for the port, after the
    computer row confirms the sandbox (``preview_upstreams.upstream_for``).
    Docker hands a host port of a stopped sandbox to the next one, so a stored
    ``host.docker.internal:<host port>`` could reach another sandbox. For the
    same reason the host ports are read from the container's current bindings
    here: a runtime cached on this worker keeps the ones from before a stop
    and start made elsewhere.
    """
    if not uses_preview_proxy(runtime._preview_base_url):
        return None
    info = await runtime._container.show()
    runtime._host_port_map, runtime._server_port_map = _port_maps(
        info, runtime._proxy_ports, runtime._server_address
    )
    if not runtime._host_port_map:
        # Stopped between the row check and here: no binding to trust, and
        # get_preview_link would fall back to the container port on the host.
        raise RuntimeError("the sandbox publishes no ports")
    link = await runtime.get_preview_link(port)
    return PreviewInfo(
        url=link.url,
        token=None,
        auth_headers=dict(link.auth_headers),
        browser_ready=False,
        process_local=True,
    )
