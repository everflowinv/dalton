"""Fake-IP exemption in the in-house fetch SSRF guard."""

from __future__ import annotations

import ipaddress
import logging
from unittest.mock import create_autospec, patch

import httpx
import pytest

from src.dalton import network as dalton_network
from src.dalton import settings as dalton_settings
from src.dalton.settings import DaltonNetworkConfig
from src.utils.guarded_fetch import (
    BlockedAddressError,
    GuardedAsyncTransport,
    _ip_is_blocked,
)


@pytest.fixture
def configured(monkeypatch):
    nets = (ipaddress.ip_network("198.18.0.0/15"),)
    monkeypatch.setattr("src.dalton.network.get_fake_ip_networks", lambda: nets)


@pytest.fixture
def unconfigured(monkeypatch):
    monkeypatch.setattr("src.dalton.network.get_fake_ip_networks", lambda: ())


def test_shipped_config_lists_fake_ip_range():
    dalton_settings.get_dalton_config.cache_clear()
    assert dalton_settings.get_dalton_config().network.fake_ip_cidrs == [
        "28.0.0.0/8",
        "198.18.0.0/15",
    ]


@pytest.mark.parametrize("ip", ["198.18.1.238", "198.18.4.174", "198.19.255.1"])
def test_fake_ip_strict_predicate_blocks_even_when_configured(configured, ip):
    # The exemption is not in the strict predicate (upstream's judgment): a
    # fake-IP is only ever allowed by the transport's real-target recheck, so
    # no range trick can put it past the check the recheck itself relies on.
    assert _ip_is_blocked(ip) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["198.18.1.238", "198.19.255.1"])
async def test_fake_ip_blocked_when_not_configured(unconfigured, ip):
    # No config exempts nothing: the strict upstream check applies unchanged,
    # and the real-target recheck is never reached.
    doh = _doh({})
    with patch.object(dalton_network, "doh_query", doh):
        with pytest.raises(BlockedAddressError, match="private/reserved"):
            await GuardedAsyncTransport().handle_async_request(httpx.Request("GET", f"http://{ip}/"))
    doh.assert_not_awaited()


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "fd00::1"],
)
def test_protected_ranges_still_blocked_when_configured(configured, ip):
    assert _ip_is_blocked(ip) is True


@pytest.mark.parametrize(
    "cidr",
    ["10.0.0.0/8", "10.1.0.0/16", "172.16.0.0/12", "192.168.0.0/24", "127.0.0.0/8",
     "169.254.169.254/32", "0.0.0.0/0", "::1/128", "fc00::/7", "fd12::/16", "::/0",
     # IPv6 ranges embedding a protected IPv4 range
     "::ffff:10.0.0.0/104", "::ffff:127.0.0.0/104", "::ffff:169.254.169.254/128",
     "::ffff:0:0/96", "::10.0.0.0/104", "64:ff9b::a9fe:a9fe/128", "2002:a00::/24",
     "2002::/16", "2000::/3"],
)
def test_overlapping_cidr_dropped_and_logged(cidr, caplog):
    with caplog.at_level(logging.ERROR, logger="src.dalton.settings"):
        cfg = DaltonNetworkConfig(fake_ip_cidrs=["198.18.0.0/15", cidr])
    assert cfg.fake_ip_cidrs == ["198.18.0.0/15"]
    assert any("overlaps protected range" in r.getMessage() for r in caplog.records)


def test_malformed_cidr_dropped_and_logged(caplog):
    with caplog.at_level(logging.ERROR, logger="src.dalton.settings"):
        cfg = DaltonNetworkConfig(fake_ip_cidrs=["not-a-cidr", "198.18.0.0/15"])
    assert cfg.fake_ip_cidrs == ["198.18.0.0/15"]
    assert any("not a valid CIDR" in r.getMessage() for r in caplog.records)


def test_bad_entry_does_not_break_whole_config():
    cfg = dalton_settings.DaltonConfig.model_validate(
        {"timezone": "UTC", "network": {"fake_ip_cidrs": ["10.0.0.0/8", "198.18.0.0/15"]}}
    )
    assert cfg.timezone == "UTC"
    assert cfg.network.fake_ip_cidrs == ["198.18.0.0/15"]


def test_dropped_range_is_not_exempt(monkeypatch):
    cfg = DaltonNetworkConfig(fake_ip_cidrs=["10.0.0.0/8"])
    nets = tuple(ipaddress.ip_network(c) for c in cfg.fake_ip_cidrs)
    monkeypatch.setattr("src.dalton.network.get_fake_ip_networks", lambda: nets)
    assert _ip_is_blocked("10.1.2.3") is True


def test_default_network_config_exempts_nothing():
    assert DaltonNetworkConfig().fake_ip_cidrs == []


@pytest.mark.parametrize(
    "ip",
    ["::ffff:10.1.2.3", "::ffff:198.18.1.1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
     "64:ff9b::a00:1", "2002:a00:1::1"],
)
def test_embedded_ipv4_never_exempt(monkeypatch, ip):
    # Even a (now impossible) configured IPv6 range covering it does not exempt it.
    nets = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("::/0"))
    monkeypatch.setattr("src.dalton.network.get_fake_ip_networks", lambda: nets)
    assert dalton_network.is_fake_ip_exempt(ipaddress.ip_address(ip)) is False


def test_resolvers_default_and_non_https_dropped(caplog):
    assert DaltonNetworkConfig().fake_ip_real_resolver == [
        "https://1.1.1.1/dns-query",
        "https://dns.google/resolve",
    ]
    with caplog.at_level(logging.ERROR, logger="src.dalton.settings"):
        cfg = DaltonNetworkConfig(fake_ip_real_resolver=["http://1.1.1.1/dns-query", "https://x/dns"])
    assert cfg.fake_ip_real_resolver == ["https://x/dns"]
    assert any("not an https URL" in r.getMessage() for r in caplog.records)


def _doh(answers: dict[tuple[str, str], list[str] | Exception]):
    """An autospec'd ``doh_query`` answering per (resolver, rtype)."""

    async def side_effect(client, resolver, host, rtype):
        result = answers.get((resolver, rtype), [])
        if isinstance(result, Exception):
            raise result
        return result

    return create_autospec(dalton_network.doh_query, side_effect=side_effect)


R1, R2 = "https://1.1.1.1/dns-query", "https://dns.google/resolve"


@pytest.fixture
def resolvers(monkeypatch):
    monkeypatch.setattr("src.dalton.network.get_fake_ip_real_resolvers", lambda: [R1, R2])


def _browser_session():
    from scrapling.engines._browsers._controllers import AsyncDynamicSession

    return create_autospec(AsyncDynamicSession, instance=True)


async def _fetch(url: str, dns: list[str], doh):
    sentinel = httpx.Response(200, content=b"ok")
    with patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=dns), patch.object(
        dalton_network, "doh_query", doh
    ), patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", autospec=True, return_value=sentinel
    ) as delegated:
        resp = await GuardedAsyncTransport().handle_async_request(httpx.Request("GET", url))
    assert resp is sentinel
    delegated.assert_awaited_once()


@pytest.mark.asyncio
async def test_fake_ip_host_with_public_real_ip_allowed(configured, resolvers):
    doh = _doh({(R1, "A"): ["162.159.1.1"], (R1, "AAAA"): ["2606:4700::1"]})
    await _fetch("https://www.sec.gov/", ["198.18.1.238"], doh)
    assert [c.args[3] for c in doh.await_args_list] == ["A", "AAAA"]
    assert all(c.args[2] == "www.sec.gov" for c in doh.await_args_list)


@pytest.mark.asyncio
async def test_falls_back_to_second_resolver(configured, resolvers):
    doh = _doh({(R1, "A"): httpx.ConnectTimeout("t"), (R2, "A"): ["162.159.1.1"]})
    await _fetch("https://www.sec.gov/", ["198.18.1.238"], doh)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "real",
    [["127.0.0.1"], ["10.1.2.3"], ["169.254.169.254"], ["192.168.0.5"], ["::1"],
     ["8.8.8.8", "172.16.0.1"], ["198.18.0.9"], ["::ffff:10.0.0.1"]],
)
async def test_fake_ip_host_with_private_real_ip_blocked(configured, resolvers, real):
    doh = _doh({(R1, "A"): real})
    with pytest.raises(BlockedAddressError, match="real address"):
        await _fetch("http://rebind.example/", ["198.18.3.3"], doh)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answers",
    [
        {(R1, "A"): httpx.ConnectError("x"), (R2, "A"): httpx.ConnectError("y")},
        {(R1, "A"): dalton_network.RealResolutionError("status 3"), (R2, "AAAA"): httpx.ReadTimeout("t")},
        {},  # NOERROR but no records
    ],
)
async def test_doh_failure_or_empty_blocks(configured, resolvers, answers):
    with pytest.raises(BlockedAddressError, match="real address lookup"):
        await _fetch("https://www.sec.gov/", ["198.18.1.238"], _doh(answers))


@pytest.mark.asyncio
async def test_partial_private_answer_blocks_despite_later_public_resolver(configured, resolvers):
    doh = _doh({
        (R1, "A"): ["127.0.0.1"], (R1, "AAAA"): httpx.ReadTimeout("t"),
        (R2, "A"): ["8.8.8.8"], (R2, "AAAA"): [],
    })
    with pytest.raises(BlockedAddressError, match="real address 127.0.0.1"):
        await _fetch("http://rebind.example/", ["198.18.3.3"], doh)


@pytest.mark.asyncio
async def test_private_aaaa_after_a_timeout_blocks(configured, resolvers):
    doh = _doh({
        (R1, "A"): httpx.ReadTimeout("t"), (R1, "AAAA"): ["::1"],
        (R2, "A"): ["8.8.8.8"], (R2, "AAAA"): [],
    })
    with pytest.raises(BlockedAddressError, match="real address ::1"):
        await _fetch("http://rebind.example/", ["198.18.3.3"], doh)


@pytest.mark.asyncio
async def test_partial_public_answer_then_full_public_allowed(configured, resolvers):
    doh = _doh({
        (R1, "A"): ["8.8.4.4"], (R1, "AAAA"): httpx.ReadTimeout("t"),
        (R2, "A"): ["8.8.8.8"], (R2, "AAAA"): ["2001:4860:4860::8888"],
    })
    await _fetch("https://www.sec.gov/", ["198.18.1.238"], doh)
    assert doh.await_count == 4


@pytest.mark.asyncio
async def test_partial_public_answer_alone_does_not_allow(configured, resolvers):
    doh = _doh({
        (R1, "A"): ["8.8.4.4"], (R1, "AAAA"): httpx.ReadTimeout("t"),
        (R2, "A"): httpx.ConnectError("x"), (R2, "AAAA"): ["2001:4860:4860::8888"],
    })
    with pytest.raises(BlockedAddressError, match="no resolver gave a complete answer"):
        await _fetch("https://www.sec.gov/", ["198.18.1.238"], doh)


@pytest.mark.asyncio
async def test_nxdomain_on_one_type_falls_back(configured, resolvers):
    nx = dalton_network.RealResolutionError("answered status 3")
    doh = _doh({
        (R1, "A"): ["8.8.4.4"], (R1, "AAAA"): nx,
        (R2, "A"): ["8.8.8.8"], (R2, "AAAA"): [],
    })
    await _fetch("https://www.sec.gov/", ["198.18.1.238"], doh)


@pytest.mark.asyncio
async def test_nxdomain_everywhere_blocks(configured, resolvers):
    nx = dalton_network.RealResolutionError("answered status 3")
    doh = _doh({(r, t): nx for r in (R1, R2) for t in ("A", "AAAA")})
    with pytest.raises(BlockedAddressError, match="real address lookup"):
        await _fetch("https://nx.example/", ["198.18.1.238"], doh)


@pytest.mark.asyncio
async def test_no_resolvers_configured_blocks(configured, monkeypatch):
    monkeypatch.setattr("src.dalton.network.get_fake_ip_real_resolvers", list)
    with pytest.raises(BlockedAddressError, match="real address lookup"):
        await _fetch("https://www.sec.gov/", ["198.18.1.238"], _doh({}))


@pytest.mark.asyncio
async def test_fake_ip_literal_blocked(configured, resolvers):
    doh = _doh({(R1, "A"): ["8.8.8.8"]})
    with pytest.raises(BlockedAddressError, match="fake-IP literal"):
        await GuardedAsyncTransport().handle_async_request(httpx.Request("GET", "http://198.18.1.238/"))
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_fake_public_host_skips_doh(configured, resolvers):
    doh = _doh({})
    await _fetch("https://example.com/", ["93.184.216.34"], doh)
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_transport_blocks_loopback_when_configured(configured):
    with pytest.raises(BlockedAddressError, match="private/reserved"):
        await GuardedAsyncTransport().handle_async_request(
            httpx.Request("GET", "http://127.0.0.1:8000/health")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dns",
    [
        ["198.18.3.3", "10.1.2.3"],
        ["10.1.2.3", "198.18.3.3"],
        ["198.18.3.3", "::ffff:10.1.2.3"],
    ],
)
async def test_private_answer_alongside_a_fake_ip_blocks(configured, resolvers, dns):
    """A fake-IP defers only itself: a non-fake private answer in the same
    response is blocked by the strict check, before any recheck runs."""
    doh = _doh({(R1, "A"): ["8.8.8.8"]})
    with patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=dns), patch.object(
        dalton_network, "doh_query", doh
    ):
        with pytest.raises(BlockedAddressError, match="private/reserved"):
            await GuardedAsyncTransport().handle_async_request(
                httpx.Request("GET", "http://mixed.example/")
            )
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_allowed_fake_ip_dials_the_rechecked_real_ip_pinned_to_the_hostname(
    configured, resolvers
):
    """The fake-IP answer is never the dial target: behind a fake-IP proxy
    whatever maps it back re-resolves the hostname, and that answer could
    name a private host the recheck never saw (an attack domain answering a
    public record to DoH while the proxy resolves it internally). Asserted at
    httpcore's TCP dial, TLS handshake, and HTTP/1.1 connection — the layers
    that actually open the socket, verify the certificate against
    ``server_hostname``, and send the request."""
    import httpcore
    from httpcore._async.http11 import AsyncHTTP11Connection
    from httpcore._backends.auto import AutoBackend
    from httpcore._backends.base import AsyncNetworkStream

    doh = _doh({(R1, "A"): ["162.159.1.1"], (R1, "AAAA"): ["2606:4700::1"]})
    stream = create_autospec(AsyncNetworkStream, instance=True)
    stream.start_tls.return_value = stream
    stream.get_extra_info.return_value = None

    with patch(
        "src.utils.guarded_fetch._resolve", autospec=True, return_value=["198.18.1.238"]
    ), patch.object(dalton_network, "doh_query", doh), patch.object(
        AutoBackend, "connect_tcp", autospec=True, return_value=stream
    ) as connect_tcp, patch.object(
        AsyncHTTP11Connection,
        "handle_async_request",
        autospec=True,
        return_value=httpcore.Response(200, content=b"ok"),
    ) as http11:
        resp = await GuardedAsyncTransport().handle_async_request(
            httpx.Request("GET", "https://www.sec.gov/filing.pdf")
        )
    assert resp.status_code == 200
    assert connect_tcp.await_args.kwargs["host"] == "162.159.1.1"
    assert connect_tcp.await_args.kwargs["port"] == 443
    assert "198.18." not in connect_tcp.await_args.kwargs["host"]
    assert stream.start_tls.await_args.kwargs["server_hostname"] == "www.sec.gov"
    assert stream.start_tls.await_args.kwargs["ssl_context"].check_hostname is True
    _conn, sent_request = http11.await_args.args
    assert sent_request.url.host == b"162.159.1.1"
    assert b"198.18." not in bytes(sent_request.url)
    assert sent_request.extensions.get("sni_hostname") == "www.sec.gov"
    assert [
        v for k, v in sent_request.headers if k.decode("latin-1").lower() == "host"
    ] == [b"www.sec.gov"]


@pytest.mark.asyncio
async def test_an_ipv6_rechecked_address_is_bracketed_and_dialed(configured, resolvers):
    """An IPv6 record from the recheck dials as an IPv6 URL dials: bracketed
    in the pinned httpx URL (so the port is not read off the address) and
    dialed on port 443 with TLS server_hostname kept as the original host."""
    import httpcore
    from httpcore._async.http11 import AsyncHTTP11Connection
    from httpcore._backends.auto import AutoBackend
    from httpcore._backends.base import AsyncNetworkStream

    doh = _doh({(R1, "A"): [], (R1, "AAAA"): ["2606:4700::1"]})
    stream = create_autospec(AsyncNetworkStream, instance=True)
    stream.start_tls.return_value = stream
    stream.get_extra_info.return_value = None

    with patch(
        "src.utils.guarded_fetch._resolve", autospec=True, return_value=["198.18.3.3"]
    ), patch.object(dalton_network, "doh_query", doh), patch.object(
        AutoBackend, "connect_tcp", autospec=True, return_value=stream
    ) as connect_tcp, patch.object(
        AsyncHTTP11Connection,
        "handle_async_request",
        autospec=True,
        return_value=httpcore.Response(200, content=b"ok"),
    ) as http11:
        await GuardedAsyncTransport().handle_async_request(
            httpx.Request("GET", "https://www.sec.gov/a.png")
        )
    assert connect_tcp.await_args.kwargs["host"] == "2606:4700::1"
    assert connect_tcp.await_args.kwargs["port"] == 443
    assert stream.start_tls.await_args.kwargs["server_hostname"] == "www.sec.gov"
    assert stream.start_tls.await_args.kwargs["ssl_context"].check_hostname is True
    _conn, sent_request = http11.await_args.args
    assert sent_request.url.host == b"2606:4700::1"
    assert sent_request.url.port is None
    assert sent_request.extensions.get("sni_hostname") == "www.sec.gov"
    # The pinned httpx URL brackets the address per the URL spec.
    pinned = GuardedAsyncTransport._pinned(
        httpx.Request("GET", "https://www.sec.gov/a.png"), "2606:4700::1", {}
    )
    assert str(pinned.url) == "https://[2606:4700::1]/a.png"
    assert pinned.url.netloc == b"[2606:4700::1]"


@pytest.mark.asyncio
async def test_a_proxied_transport_refuses_a_fake_ip_target(configured, resolvers):
    """Through an HTTP proxy the request would hand the hostname back to the
    proxy to re-resolve, which the recheck cannot stand behind: refused before
    any lookup, never CONNECTed."""
    doh = _doh({(R1, "A"): ["162.159.1.1"], (R1, "AAAA"): []})
    with patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=["198.18.3.3"]), patch.object(
        dalton_network, "doh_query", doh
    ):
        with pytest.raises(BlockedAddressError, match="HTTP proxy"):
            await GuardedAsyncTransport(proxy="http://198.51.100.10:3128").handle_async_request(
                httpx.Request("GET", "https://www.sec.gov/a.png")
            )
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_failover_walks_only_the_rechecked_addresses(configured, resolvers):
    """Several real records: each is tried in turn on a connection failure, and
    the fake-IP answer is never one of them."""
    doh = _doh({(R1, "A"): ["162.159.1.1", "162.159.1.2"], (R1, "AAAA"): []})
    dialed: list[str] = []

    async def connect(self, request):  # noqa: ANN001
        dialed.append(request.url.host)
        if len(dialed) == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, request=request)

    with patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=["198.18.3.3"]), patch.object(
        dalton_network, "doh_query", doh
    ), patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", autospec=True, side_effect=connect
    ):
        response = await GuardedAsyncTransport().handle_async_request(
            httpx.Request("GET", "https://www.sec.gov/a.png")
        )
    assert response.status_code == 200
    assert dialed == ["162.159.1.1", "162.159.1.2"]


@pytest.mark.asyncio
async def test_doh_query_parses_json_answer():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["name"] == "www.sec.gov"
        assert request.url.params["type"] == "A"
        return httpx.Response(200, json={"Status": 0, "Answer": [
            {"type": 5, "data": "www.sec.gov.edgekey.net."},
            {"type": 1, "data": "23.1.2.3"},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await dalton_network.doh_query(client, R1, "www.sec.gov", "A") == ["23.1.2.3"]


@pytest.mark.asyncio
async def test_doh_query_nonzero_status_raises():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"Status": 3}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(dalton_network.RealResolutionError):
            await dalton_network.doh_query(client, R1, "nx.example", "A")


# ---------------------------------------------------------------------------
# Sync20 Decision 3: all three dialing points (guarded_fetch, egress_proxy,
# crawl_service worker) share guarded_fetch.resolve_guarded_ips under fake-IP.
# ---------------------------------------------------------------------------


def _fake_getaddrinfo(mapping: dict[str, list[str]]):
    import socket

    def _gai(host, port=None, *args, **kwargs):
        ips = mapping.get(host)
        if ips is None:
            raise socket.gaierror(f"unknown host {host!r}")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port or 0)) for ip in ips]

    return _gai


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["http://127.0.0.1/secret", "http://intranet.example/secret"])
async def test_guarded_fetch_fake_ip_redirect_to_internal_blocked(configured, resolvers, target):
    """Tier 1 (guarded_fetch): public fake-IP host dials real IP on hop 1,
    then a 302 redirect to an internal host is refused on hop 2."""
    dialed: list[str] = []
    doh = _doh({(R1, "A"): ["162.159.1.1"], (R1, "AAAA"): []})

    async def fake_send(self, request):  # noqa: ANN001
        dialed.append(request.url.host)
        if request.headers["host"] == "www.sec.gov":
            return httpx.Response(302, headers={"location": target}, request=request)
        return httpx.Response(200, content=b"secret", request=request)

    dns_map = {"www.sec.gov": ["198.18.1.238"], "intranet.example": ["10.0.0.5"]}

    def fake_resolve(host: str) -> list[str]:
        return dns_map.get(host, [host])

    with (
        patch("src.utils.guarded_fetch._resolve", autospec=True, side_effect=fake_resolve),
        patch.object(dalton_network, "doh_query", doh),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", autospec=True, side_effect=fake_send),
    ):
        async with httpx.AsyncClient(transport=GuardedAsyncTransport(), follow_redirects=True) as client:
            with pytest.raises(BlockedAddressError):
                await client.get("https://www.sec.gov/filing")
    assert dialed == ["162.159.1.1"]


@pytest.mark.asyncio
async def test_host_pool_rechecks_fake_ip_on_every_request_and_isolates_hosts(configured, resolvers):
    """HostPoolTransport keeps separate pools per hostname and never skips
    fake-IP recheck on a subsequent request to the same hostname."""
    calls = 0

    async def fake_doh(client, resolver, host, rtype):
        nonlocal calls
        if rtype == "AAAA":
            return []
        if host == "www.sec.gov":
            calls += 1
            return ["162.159.1.1"] if calls == 1 else ["127.0.0.1"]
        return ["162.159.1.1"]

    doh = create_autospec(dalton_network.doh_query, side_effect=fake_doh)
    dialed: list[tuple[str, str]] = []

    async def fake_send(self, request):  # noqa: ANN001
        dialed.append((request.headers["host"], request.url.host))
        return httpx.Response(200, content=b"ok", request=request)

    transport = GuardedAsyncTransport()
    with (
        patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=["198.18.1.238"]),
        patch.object(dalton_network, "doh_query", doh),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", autospec=True, side_effect=fake_send),
    ):
        r1 = await transport.handle_async_request(httpx.Request("GET", "https://www.sec.gov/a"))
        assert r1.status_code == 200
        await r1.aclose()
        # Different hostname sharing the same real IP gets its own pool entry.
        r2 = await transport.handle_async_request(httpx.Request("GET", "https://other.sec.gov/b"))
        assert r2.status_code == 200
        await r2.aclose()
        assert set(transport._pools._pools.keys()) == {
            ("www.sec.gov", "www.sec.gov"),
            ("other.sec.gov", "other.sec.gov"),
        }
        # Same hostname rebinding to a private real IP is blocked before pooling.
        with pytest.raises(BlockedAddressError, match="real address 127.0.0.1"):
            await transport.handle_async_request(httpx.Request("GET", "https://www.sec.gov/c"))
    await transport.aclose()
    assert dialed == [("www.sec.gov", "162.159.1.1"), ("other.sec.gov", "162.159.1.1")]


@pytest.mark.asyncio
async def test_egress_proxy_fake_ip_allows_public_dials_real_and_refuses_internal(
    configured, resolvers, monkeypatch
):
    """Loopback forward proxy (egress_proxy): under fake-IP config, public host
    dials verified real IP, internal host & fake-IP-to-internal are refused,
    and a follow-up hop to an internal address (redirect) is refused."""
    from harness.core.sandbox.browser_runtime import proxy_wire
    from src.tools.web.inhouse.egress_proxy import EgressProxy
    from src.utils.egress_guard import EgressBlockedError

    dns_map = {
        "www.sec.gov": ["198.18.1.238"],
        "rebind.example": ["198.18.3.3"],
        "intranet.example": ["10.0.0.5"],
    }
    monkeypatch.setattr("socket.getaddrinfo", _fake_getaddrinfo(dns_map))

    async def doh_per_host(client, resolver, host, rtype):
        if rtype == "AAAA":
            return []
        if host == "www.sec.gov":
            return ["162.159.1.1"]
        if host == "rebind.example":
            return ["127.0.0.1"]
        return []

    doh = create_autospec(dalton_network.doh_query, side_effect=doh_per_host)
    fake_streams = (object(), object())
    dial_mock = create_autospec(proxy_wire.dial, return_value=fake_streams)

    with (
        patch.object(dalton_network, "doh_query", doh),
        patch.object(proxy_wire, "dial", dial_mock),
    ):
        proxy = EgressProxy()
        # 1) Public host behind fake-IP -> dials real IP, never 198.18.x.x.
        got = await proxy._connect("www.sec.gov", 443)
        assert got is fake_streams
        assert proxy.refusal is None
        dial_mock.assert_awaited_once_with(["162.159.1.1"], 443)

        # 2) Redirect hop to internal literal -> 403 and refusal recorded.
        hop2 = await proxy._connect("127.0.0.1", 8000)
        assert hop2 == b"403 Forbidden"
        assert isinstance(proxy.refusal, EgressBlockedError)
        assert dial_mock.await_count == 1

        # 3) Internal hostname -> 403, never dialed.
        p_internal = EgressProxy()
        assert await p_internal._connect("intranet.example", 443) == b"403 Forbidden"
        assert isinstance(p_internal.refusal, EgressBlockedError)

        # 4) Fake-IP whose real IP is private -> 403, never dialed.
        p_rebind = EgressProxy()
        assert await p_rebind._connect("rebind.example", 443) == b"403 Forbidden"
        assert isinstance(p_rebind.refusal, EgressBlockedError)
        assert dial_mock.await_count == 1


@pytest.mark.asyncio
async def test_crawl_worker_fake_ip_allows_public_dials_real_and_refuses_internal_and_redirect(
    configured, resolvers, monkeypatch
):
    """Independent crawl service worker (src/dalton/crawl_service/worker.py):
    under fake-IP config, public host passes precheck and dials real IP via
    egress_proxy; internal host is refused before spawning a browser; public
    redirecting to internal raises EgressBlockedError."""
    from contextlib import asynccontextmanager

    from harness.core.sandbox.browser_runtime import proxy_wire
    from mcp_servers import _browser
    from src.dalton.crawl_service import worker as crawl_worker
    from src.tools.web.inhouse import egress_proxy as proxy_mod
    from src.tools.web.inhouse.egress_proxy import EgressProxy
    from src.utils.egress_guard import EgressBlockedError

    dns_map = {
        "www.sec.gov": ["198.18.1.238"],
        "rebind.example": ["198.18.3.3"],
        "intranet.example": ["10.0.0.5"],
    }
    monkeypatch.setattr("socket.getaddrinfo", _fake_getaddrinfo(dns_map))

    async def doh_per_host(client, resolver, host, rtype):
        if rtype == "AAAA":
            return []
        if host == "www.sec.gov":
            return ["162.159.1.1"]
        if host == "rebind.example":
            return ["127.0.0.1"]
        return []

    doh = create_autospec(dalton_network.doh_query, side_effect=doh_per_host)
    fake_streams = (object(), object())
    dial_mock = create_autospec(proxy_wire.dial, return_value=fake_streams)
    active_proxies: list[EgressProxy] = []

    @asynccontextmanager
    async def fake_egress_proxy():
        proxy = EgressProxy()
        proxy.url = "http://127.0.0.1:43210"
        active_proxies.append(proxy)
        yield proxy

    class _FakePage:
        status = 200
        url = "https://www.sec.gov/filing"
        encoding = "utf-8"
        headers = {"content-type": "text/html"}
        body = b"<html><title>OK</title><body>" + b"x" * 300 + b"</body></html>"

        def css(self, _sel):
            return type("_N", (), {"get": lambda self: "OK"})()

    seen_proxy_urls: list[str | None] = []

    def fake_make_session(mode, *, timeout_ms, disable_resources=True, network_idle=True, proxy=None):
        seen_proxy_urls.append(proxy)
        return _browser_session()

    async def public_fetch_with_session(session, url, **kwargs):
        # Browser opens tunnel to public host via egress_proxy -> dials real IP.
        res = await active_proxies[-1]._connect("www.sec.gov", 443)
        assert res is fake_streams
        page = _FakePage()
        return page, page.body.decode(), 200

    async def redirect_inward_fetch_with_session(session, url, **kwargs):
        # Hop 1 succeeds to real IP, hop 2 redirects inward -> proxy refuses.
        assert await active_proxies[-1]._connect("www.sec.gov", 443) is fake_streams
        assert await active_proxies[-1]._connect("127.0.0.1", 8000) == b"403 Forbidden"
        return type("_Err", (), {"url": "chrome-error://chromewebdata/"})(), "", 403

    make_sess_mock = create_autospec(_browser.make_session, side_effect=fake_make_session)

    with (
        patch.object(dalton_network, "doh_query", doh),
        patch.object(proxy_wire, "dial", dial_mock),
        patch.object(proxy_mod, "egress_proxy", fake_egress_proxy),
        patch.object(_browser, "make_session", make_sess_mock),
    ):
        # 1) Public host under fake-IP succeeds and dials verified real IP.
        with patch.object(
            _browser,
            "fetch_with_session",
            create_autospec(_browser.fetch_with_session, side_effect=public_fetch_with_session),
        ):
            out = await crawl_worker._fetch(
                {"url": "https://www.sec.gov/filing", "tier": "browser", "timeout_ms": 5000}
            )
        assert out["ok"] is True
        assert seen_proxy_urls == ["http://127.0.0.1:43210"]
        dial_mock.assert_awaited_once_with(["162.159.1.1"], 443)

        # 2) Internal hostname and fake-IP-to-private refused before spawning any browser.
        make_sess_mock.reset_mock()
        for bad_url in ("http://intranet.example/secret", "https://rebind.example/secret"):
            with pytest.raises(EgressBlockedError):
                await crawl_worker._fetch({"url": bad_url, "tier": "browser", "timeout_ms": 5000})
        make_sess_mock.assert_not_called()

        # 3) Public host redirecting inward raises EgressBlockedError.
        with patch.object(
            _browser,
            "fetch_with_session",
            create_autospec(
                _browser.fetch_with_session, side_effect=redirect_inward_fetch_with_session
            ),
        ):
            with pytest.raises(EgressBlockedError):
                await crawl_worker._fetch(
                    {"url": "https://www.sec.gov/redir", "tier": "browser", "timeout_ms": 5000}
                )


@pytest.mark.asyncio
async def test_all_three_dialers_call_the_same_resolve_guarded_ips(
    configured, resolvers, monkeypatch
):
    """Decision 3: Tier 1 (guarded_fetch), loopback forward proxy (egress_proxy),
    and the independent crawler worker all share the single fake-IP DoH check
    ``src.dalton.network.fake_ip_block_reason``."""
    from contextlib import asynccontextmanager

    from harness.core.sandbox.browser_runtime import proxy_wire
    from mcp_servers import _browser
    from src.dalton.crawl_service import worker as crawl_worker
    from src.tools.web.inhouse import egress_proxy as proxy_mod
    from src.tools.web.inhouse.egress_proxy import EgressProxy

    dns_map = {
        "tier1.sec.gov": ["198.18.1.1"],
        "proxy.sec.gov": ["198.18.1.2"],
        "worker.sec.gov": ["198.18.1.3"],
    }
    monkeypatch.setattr("socket.getaddrinfo", _fake_getaddrinfo(dns_map))
    doh = _doh({(R1, "A"): ["162.159.1.1"], (R1, "AAAA"): []})
    fake_streams = (object(), object())
    dial_mock = create_autospec(proxy_wire.dial, return_value=fake_streams)
    active_proxies: list[EgressProxy] = []

    @asynccontextmanager
    async def fake_egress_proxy():
        proxy = EgressProxy()
        proxy.url = "http://127.0.0.1:43211"
        active_proxies.append(proxy)
        yield proxy

    async def worker_fetch_with_session(session, url, **kwargs):
        await active_proxies[-1]._connect("worker.sec.gov", 443)
        page = type(
            "_P",
            (),
            {
                "status": 200,
                "url": url,
                "encoding": "utf-8",
                "headers": {},
                "body": b"<html><body>" + b"ok " * 100 + b"</body></html>",
                "css": lambda self, _s: type("_N", (), {"get": lambda self: ""})(),
            },
        )()
        return page, page.body.decode(), 200

    with (
        patch.object(dalton_network, "doh_query", doh),
        patch.object(proxy_wire, "dial", dial_mock),
        patch.object(proxy_mod, "egress_proxy", fake_egress_proxy),
        patch.object(
            _browser,
            "make_session",
            create_autospec(_browser.make_session, return_value=_browser_session()),
        ),
        patch.object(
            _browser,
            "fetch_with_session",
            create_autospec(_browser.fetch_with_session, side_effect=worker_fetch_with_session),
        ),
        patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            autospec=True,
            return_value=httpx.Response(200, content=b"ok"),
        ),
        patch.object(
            dalton_network,
            "fake_ip_block_reason",
            wraps=dalton_network.fake_ip_block_reason,
        ) as shared_check,
    ):
        # 1) Tier 1 guarded_fetch
        await GuardedAsyncTransport().handle_async_request(
            httpx.Request("GET", "https://tier1.sec.gov/")
        )
        # 2) Loopback forward proxy
        assert await EgressProxy()._connect("proxy.sec.gov", 443) is fake_streams
        # 3) Independent crawler worker
        res = await crawl_worker._fetch(
            {"url": "https://worker.sec.gov/", "tier": "browser", "timeout_ms": 5000}
        )
        assert res["ok"] is True

    called_hosts = [call.args[0] for call in shared_check.await_args_list]
    assert "tier1.sec.gov" in called_hosts
    assert "proxy.sec.gov" in called_hosts
    assert "worker.sec.gov" in called_hosts


@pytest.fixture
def configured_28(monkeypatch):
    nets = (ipaddress.ip_network("28.0.0.0/8"), ipaddress.ip_network("198.18.0.0/15"))
    monkeypatch.setattr("src.dalton.network.get_fake_ip_networks", lambda: nets)


@pytest.mark.asyncio
async def test_28_range_fake_ip_triggers_doh_and_blocks_private_real_ip(configured_28, resolvers):
    """28.0.0.0/8 is global to stdlib ``ipaddress``; configured as fake-IP it must
    still run DoH, dial the verified real public IP, and block private real IPs."""
    dialed: list[str] = []

    async def fake_send(self, request):  # noqa: ANN001
        dialed.append(request.url.host)
        return httpx.Response(200, content=b"ok", request=request)

    doh_pub = _doh({(R1, "A"): ["93.184.216.34"], (R1, "AAAA"): []})
    with (
        patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=["28.0.15.227"]),
        patch.object(dalton_network, "doh_query", doh_pub),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", autospec=True, side_effect=fake_send),
    ):
        resp = await GuardedAsyncTransport().handle_async_request(
            httpx.Request("GET", "https://example.com/")
        )
    assert resp.status_code == 200
    assert dialed == ["93.184.216.34"]
    assert [c.args[3] for c in doh_pub.await_args_list] == ["A", "AAAA"]

    doh_priv = _doh({(R1, "A"): ["127.0.0.1"], (R1, "AAAA"): []})
    with (
        patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=["28.0.65.126"]),
        patch.object(dalton_network, "doh_query", doh_priv),
    ):
        with pytest.raises(BlockedAddressError, match="real address 127.0.0.1"):
            await GuardedAsyncTransport().handle_async_request(
                httpx.Request("GET", "https://rebind.example/")
            )

    with patch("src.utils.guarded_fetch._resolve", autospec=True, return_value=["28.0.15.227"]):
        with pytest.raises(BlockedAddressError, match="fake-IP literal"):
            await GuardedAsyncTransport().handle_async_request(
                httpx.Request("GET", "http://28.0.15.227/")
            )


@pytest.mark.asyncio
async def test_egress_proxy_28_fake_ip_runs_doh_allows_public_and_blocks_private(
    configured_28, resolvers, monkeypatch
):
    """egress_proxy verifies 28.x answers via DoH in a single lookup: public real IP
    is dialed directly, private real IP is refused, DNS failure returns 502, and
    upstream's ``resolve_public_ips`` seam keeps working."""
    import socket

    from harness.core.sandbox.browser_runtime import proxy_wire
    from src.tools.web.inhouse import egress_proxy as proxy_mod
    from src.tools.web.inhouse.egress_proxy import EgressProxy
    from src.utils.egress_guard import EgressBlockedError, EgressResolutionError

    dns_map = {
        "example.com": ["28.0.15.227"],
        "rebind.example": ["28.0.65.126"],
    }
    gai_mock = create_autospec(socket.getaddrinfo, side_effect=_fake_getaddrinfo(dns_map))
    monkeypatch.setattr("socket.getaddrinfo", gai_mock)

    async def doh_per_host(client, resolver, host, rtype):
        if rtype == "AAAA":
            return []
        if host == "example.com":
            return ["93.184.216.34"]
        if host == "rebind.example":
            return ["127.0.0.1"]
        return []

    doh = create_autospec(dalton_network.doh_query, side_effect=doh_per_host)
    fake_streams = (object(), object())
    dial_mock = create_autospec(proxy_wire.dial, return_value=fake_streams)

    with (
        patch.object(dalton_network, "doh_query", doh),
        patch.object(proxy_wire, "dial", dial_mock),
    ):
        p_pub = EgressProxy()
        assert await p_pub._connect("example.com", 443) is fake_streams
        assert p_pub.refusal is None
        assert gai_mock.call_count == 1
        dial_mock.assert_awaited_once_with(["93.184.216.34"], 443)

        p_priv = EgressProxy()
        assert await p_priv._connect("rebind.example", 443) == b"403 Forbidden"
        assert isinstance(p_priv.refusal, EgressBlockedError)
        assert dial_mock.await_count == 1

        p_nx = EgressProxy()
        assert await p_nx._connect("nxdomain.invalid", 443) == b"502 Bad Gateway"
        assert isinstance(p_nx.failure, EgressResolutionError)

        # Upstream test_egress_proxy seam: overriding proxy_mod.resolve_public_ips
        # for ``public.test`` -> loopback still dials through without refusal.
        async def _public_test_resolve(host, **kwargs):
            return ["127.0.0.1"]

        with patch.object(
            proxy_mod,
            "resolve_public_ips",
            create_autospec(proxy_mod.resolve_public_ips, side_effect=_public_test_resolve),
        ):
            p_seam = EgressProxy()
            assert await p_seam._connect("public.test", 8080) is fake_streams
            assert dial_mock.await_args_list[-1].args == (["127.0.0.1"], 8080)


@pytest.mark.asyncio
async def test_scrapling_tier1_28_fake_ip_refused_by_proxy_and_public_dials_real(
    configured_28, resolvers, monkeypatch
):
    """ScraplingCrawler._tier1_fetch delegates 28.x fake-IP verification to egress_proxy:
    private real IP is refused by the proxy and surfaced as EgressBlockedError;
    public real IP dials the verified real IP."""
    import socket
    from contextlib import asynccontextmanager

    from harness.core.sandbox.browser_runtime import proxy_wire
    from src.tools.web.inhouse import scrapling_crawler as crawler_mod
    from src.tools.web.inhouse.egress_proxy import EgressProxy
    from src.tools.web.inhouse.scrapling_crawler import ScraplingCrawler
    from src.utils.egress_guard import EgressBlockedError

    dns_map = {
        "example.com": ["28.0.15.227"],
        "rebind.example": ["28.0.65.126"],
    }
    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(socket.getaddrinfo, side_effect=_fake_getaddrinfo(dns_map)),
    )

    async def doh_per_host(client, resolver, host, rtype):
        if rtype == "AAAA":
            return []
        if host == "example.com":
            return ["93.184.216.34"]
        if host == "rebind.example":
            return ["127.0.0.1"]
        return []

    doh = create_autospec(dalton_network.doh_query, side_effect=doh_per_host)
    fake_streams = (object(), object())
    dial_mock = create_autospec(proxy_wire.dial, return_value=fake_streams)
    active_proxies: list[EgressProxy] = []

    @asynccontextmanager
    async def fake_egress_proxy():
        proxy = EgressProxy()
        proxy.url = "http://127.0.0.1:43212"
        active_proxies.append(proxy)
        yield proxy

    good_html = "<html><body>" + "<p>Public content</p>" * 20 + "</body></html>"

    async def fake_fetch_fast(url, *, timeout_s=15.0, proxy=None):
        assert proxy == "http://127.0.0.1:43212"
        host = httpx.URL(url).host
        res = await active_proxies[-1]._connect(host, 443)
        if res == b"403 Forbidden":
            raise RuntimeError("CONNECT tunnel failed, response 403")
        assert res is fake_streams
        return object(), good_html, 200

    fetch_fast_mock = create_autospec(crawler_mod.fetch_fast, side_effect=fake_fetch_fast)
    crawler = ScraplingCrawler()

    with (
        patch.object(dalton_network, "doh_query", doh),
        patch.object(proxy_wire, "dial", dial_mock),
        patch.object(crawler_mod, "egress_proxy", fake_egress_proxy),
        patch.object(crawler_mod, "fetch_fast", fetch_fast_mock),
    ):
        with pytest.raises(EgressBlockedError):
            await crawler._tier1_fetch("https://rebind.example/secret")
        dial_mock.assert_not_awaited()

        _page, html_body, status = await crawler._tier1_fetch("https://example.com/page")
        assert status == 200
        assert html_body == good_html
        dial_mock.assert_awaited_once_with(["93.184.216.34"], 443)


@pytest.mark.asyncio
async def test_crawl_worker_28_fake_ip_refused_by_proxy_and_public_dials_real(
    configured_28, resolvers, monkeypatch
):
    """Independent crawl service worker delegates 28.x fake-IP verification to
    egress_proxy: private real IP is refused via proxy.refusal (EgressBlockedError);
    public real IP dials the verified real IP."""
    import socket
    from contextlib import asynccontextmanager

    from harness.core.sandbox.browser_runtime import proxy_wire
    from mcp_servers import _browser
    from src.dalton.crawl_service import worker as crawl_worker
    from src.tools.web.inhouse import egress_proxy as proxy_mod
    from src.tools.web.inhouse.egress_proxy import EgressProxy
    from src.utils.egress_guard import EgressBlockedError

    dns_map = {
        "example.com": ["28.0.15.227"],
        "rebind.example": ["28.0.65.126"],
    }
    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(socket.getaddrinfo, side_effect=_fake_getaddrinfo(dns_map)),
    )

    async def doh_per_host(client, resolver, host, rtype):
        if rtype == "AAAA":
            return []
        if host == "example.com":
            return ["93.184.216.34"]
        if host == "rebind.example":
            return ["127.0.0.1"]
        return []

    doh = create_autospec(dalton_network.doh_query, side_effect=doh_per_host)
    fake_streams = (object(), object())
    dial_mock = create_autospec(proxy_wire.dial, return_value=fake_streams)
    active_proxies: list[EgressProxy] = []

    @asynccontextmanager
    async def fake_egress_proxy():
        proxy = EgressProxy()
        proxy.url = "http://127.0.0.1:43213"
        active_proxies.append(proxy)
        yield proxy

    async def fetch_via_proxy(session, url, **kwargs):
        host = httpx.URL(url).host
        res = await active_proxies[-1]._connect(host, 443)
        if res == b"403 Forbidden":
            return type("_Err", (), {"url": "chrome-error://chromewebdata/"})(), "", 403
        assert res is fake_streams
        page = type(
            "_P",
            (),
            {
                "status": 200,
                "url": url,
                "encoding": "utf-8",
                "headers": {"content-type": "text/html"},
                "body": b"<html><title>OK</title><body>" + b"x" * 300 + b"</body></html>",
                "css": lambda self, _s: type("_N", (), {"get": lambda self: "OK"})(),
            },
        )()
        return page, page.body.decode(), 200

    make_sess_mock = create_autospec(_browser.make_session, return_value=_browser_session())

    with (
        patch.object(dalton_network, "doh_query", doh),
        patch.object(proxy_wire, "dial", dial_mock),
        patch.object(proxy_mod, "egress_proxy", fake_egress_proxy),
        patch.object(_browser, "make_session", make_sess_mock),
        patch.object(
            _browser,
            "fetch_with_session",
            create_autospec(_browser.fetch_with_session, side_effect=fetch_via_proxy),
        ),
    ):
        with pytest.raises(EgressBlockedError):
            await crawl_worker._fetch(
                {"url": "https://rebind.example/secret", "tier": "browser", "timeout_ms": 5000}
            )
        dial_mock.assert_not_awaited()

        out = await crawl_worker._fetch(
            {"url": "https://example.com/page", "tier": "browser", "timeout_ms": 5000}
        )
        assert out["ok"] is True
        dial_mock.assert_awaited_once_with(["93.184.216.34"], 443)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "real_ips",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["192.168.1.10"],
        ["::1"],
        ["93.184.216.34", "172.16.0.1"],
    ],
)
async def test_pin_public_url_28_fake_ip_private_real_address_raises(
    configured_28, resolvers, monkeypatch, real_ips
):
    import socket

    from src.utils.egress_guard import EgressBlockedError, pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"rebind.example": ["28.0.65.126"]})
        ),
    )
    doh = _doh({(R1, "A"): real_ips})

    with patch.object(dalton_network, "doh_query", doh):
        with pytest.raises(EgressBlockedError, match="real address"):
            await pin_public_url("https://rebind.example/v1/resource")

    assert doh.await_count >= 1


@pytest.mark.asyncio
async def test_pin_public_url_28_fake_ip_doh_failure_fails_closed(
    configured_28, resolvers, monkeypatch
):
    import socket

    from src.utils.egress_guard import EgressBlockedError, pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"api.example.com": ["28.0.15.227"]})
        ),
    )
    doh = _doh({
        (R1, "A"): httpx.ConnectTimeout("timeout"),
        (R2, "A"): httpx.ConnectTimeout("timeout"),
    })

    with patch.object(dalton_network, "doh_query", doh):
        with pytest.raises(EgressBlockedError, match="real address lookup"):
            await pin_public_url("https://api.example.com/v1/resource")


@pytest.mark.asyncio
@pytest.mark.parametrize("literal_host", ["28.0.15.227", "28.0.0.1."])
async def test_pin_public_url_fake_ip_literal_rejected_without_doh(
    configured_28, resolvers, literal_host
):
    from src.utils.egress_guard import EgressBlockedError, pin_public_url

    doh = _doh({})
    with patch.object(dalton_network, "doh_query", doh):
        with pytest.raises(EgressBlockedError, match="fake-IP literal"):
            await pin_public_url(f"https://{literal_host}/v1/resource")

    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_pin_public_url_28_fake_ip_public_real_address_pins_real_ip(
    configured_28, resolvers, monkeypatch
):
    import socket

    from src.utils.egress_guard import PinnedTarget, pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"api.example.com": ["28.0.15.227"]})
        ),
    )
    doh = _doh({(R1, "A"): ["93.184.216.34"], (R1, "AAAA"): []})

    with patch.object(dalton_network, "doh_query", doh):
        pinned = await pin_public_url("https://api.example.com:8443/v1/data?x=1")

    assert pinned == PinnedTarget(
        url="https://93.184.216.34:8443/v1/data?x=1",
        host="api.example.com",
        ip="93.184.216.34",
        authority="api.example.com:8443",
    )
    url, headers, extensions = pinned.pinned_kwargs()
    assert url == "https://93.184.216.34:8443/v1/data?x=1"
    assert headers["Host"] == "api.example.com:8443"
    assert extensions == {"sni_hostname": "api.example.com"}
    assert [c.args[3] for c in doh.await_args_list] == ["A", "AAAA"]
    assert all(c.args[2] == "api.example.com" for c in doh.await_args_list)


@pytest.mark.asyncio
async def test_pin_public_url_unconfigured_fake_ip_skips_doh(
    unconfigured, resolvers, monkeypatch
):
    import socket

    from src.utils.egress_guard import pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"api.example.com": ["28.0.15.227"]})
        ),
    )
    doh = _doh({(R1, "A"): ["127.0.0.1"]})

    with patch.object(dalton_network, "doh_query", doh):
        pinned = await pin_public_url("https://api.example.com/v1/data")

    assert pinned.ip == "28.0.15.227"
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_pin_public_url_non_matching_public_ip_skips_doh(
    configured_28, resolvers, monkeypatch
):
    import socket

    from src.utils.egress_guard import pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"api.example.com": ["93.184.216.34"]})
        ),
    )
    doh = _doh({(R1, "A"): ["127.0.0.1"]})

    with patch.object(dalton_network, "doh_query", doh):
        pinned = await pin_public_url("https://api.example.com/v1/data")

    assert pinned.ip == "93.184.216.34"
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_pin_public_url_listed_fake_ip_range_skips_doh(configured_28, resolvers, monkeypatch):
    import socket

    from src.utils.egress_guard import pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"internal.example": ["28.0.15.227"]})
        ),
    )
    doh = _doh({(R1, "A"): ["127.0.0.1"]})

    with patch.object(dalton_network, "doh_query", doh):
        pinned = await pin_public_url(
            "https://internal.example/mcp",
            allowed_networks=(ipaddress.ip_network("28.0.0.0/8"),),
        )

    assert pinned.ip == "28.0.15.227"
    doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_pin_public_url_other_allowed_network_still_verifies_fake_ip(
    configured_28, resolvers, monkeypatch
):
    import socket

    from src.utils.egress_guard import EgressBlockedError, pin_public_url

    monkeypatch.setattr(
        "socket.getaddrinfo",
        create_autospec(
            socket.getaddrinfo, side_effect=_fake_getaddrinfo({"internal.example": ["28.0.15.227"]})
        ),
    )
    doh = _doh({(R1, "A"): ["127.0.0.1"]})

    with patch.object(dalton_network, "doh_query", doh), pytest.raises(EgressBlockedError):
        await pin_public_url(
            "https://internal.example/mcp",
            allowed_networks=(ipaddress.ip_network("10.0.0.0/8"),),
        )

    doh.assert_awaited()
