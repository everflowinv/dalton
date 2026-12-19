"""Fake-IP exemption for the in-house fetch SSRF guard.

The host proxy runs in fake-IP mode, so inside the backend container DNS
answers every public host with an address from ``network.fake_ip_cidrs``
(e.g. ``28.0.0.0/8`` or ``198.18.0.0/15``). A fake-IP says
nothing about where the proxy will connect: the proxy resolves the hostname
itself. So an exempt address is only half the check; the guard must also look
up the host's real addresses (DNS-over-HTTPS, past the fake-IP resolver) and
apply its normal blocked-address test to each of them, failing closed when
that lookup cannot be done. A configured range overlapping the protected
ranges is dropped when the config loads, and the address is checked again here.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from src.dalton.settings import (
    _EMBEDDED_IPV4_PREFIXES,
    NEVER_EXEMPT_NETWORKS,
    get_fake_ip_networks,
    get_fake_ip_real_resolvers,
)

logger = logging.getLogger(__name__)

DOH_TIMEOUT_S = 3.0
_RECORD_TYPES = {"A": 1, "AAAA": 28}


def is_fake_ip_exempt(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether ``addr`` is a proxy fake-IP the guard should let through."""
    networks = get_fake_ip_networks()
    if not networks:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    # An IPv6 address carrying an IPv4 one (mapped, compatible, NAT64, 6to4) can
    # reach whatever that IPv4 address is; none of them is a fake-IP.
    if addr.version == 6 and any(addr in prefix for prefix, _ in _EMBEDDED_IPV4_PREFIXES):
        return False
    if any(addr in n for n in NEVER_EXEMPT_NETWORKS if n.version == addr.version):
        return False
    return any(addr in n for n in networks if n.version == addr.version)


class RealResolutionError(Exception):
    """The real addresses of a fake-IP host could not be established."""


async def doh_query(client: httpx.AsyncClient, resolver: str, host: str, rtype: str) -> list[str]:
    """One DoH JSON query; raises unless the resolver answered NOERROR."""
    resp = await client.get(
        resolver,
        params={"name": host, "type": rtype},
        headers={"accept": "application/dns-json"},
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("Status") != 0:
        raise RealResolutionError(f"{resolver} answered status {body.get('Status')} for {host} {rtype}")
    want = _RECORD_TYPES[rtype]
    return [str(a["data"]) for a in body.get("Answer") or [] if a.get("type") == want]


async def real_target_block_reason(
    host: str, is_blocked: Callable[[str], bool]
) -> tuple[str | None, list[str] | None]:
    """Why the host's real A/AAAA records forbid the request, with the records
    that allowed it, or ``(reason, None)``.

    Every record any resolver returns is checked as it arrives, partial answers
    included, and one blocked address blocks the request whatever a later
    resolver says. Falling back only serves to get an answer at all: allowing
    takes one resolver answering both A and AAAA without error, with records.

    On allow the winning resolver's complete record set is returned with it:
    those are the only addresses the caller may connect to, since the fake-IP
    resolver's answer says nothing about where a connection would land.
    """
    resolvers = get_fake_ip_real_resolvers()
    if not resolvers:
        return _lookup_failed(host, "no network.fake_ip_real_resolver configured"), None
    errors: list[str] = []
    # The resolver client is deliberately unguarded: its own target is a fixed
    # configured URL, and routing it through the guard would recurse.
    async with httpx.AsyncClient(timeout=DOH_TIMEOUT_S) as client:
        for resolver in resolvers:
            found: list[str] = []
            complete = True
            for rtype in ("A", "AAAA"):
                try:
                    records = await doh_query(client, resolver, host, rtype)
                except Exception as exc:  # noqa: BLE001 - recorded; the next resolver is tried
                    errors.append(f"{resolver} {rtype}: {type(exc).__name__}: {exc}")
                    complete = False
                    continue
                for ip in records:
                    try:
                        blocked = is_blocked(ip)
                    except ValueError:
                        return f"Blocked {host!r}: resolver returned an unparseable address {ip!r}", None
                    if blocked:
                        return f"Blocked private/reserved real address {ip} for host {host!r}", None
                found.extend(records)
            if complete and found:
                return None, found
            if complete:
                errors.append(f"{resolver}: no A/AAAA records")
    return (
        _lookup_failed(host, f"no resolver gave a complete answer ({'; '.join(errors)})"),
        None,
    )


def _lookup_failed(host: str, detail: str) -> str:
    logger.warning("fake-IP real resolution failed for %s: %s", host, detail)
    return f"Blocked {host!r}: real address lookup for a fake-IP answer failed ({detail})"


async def fake_ip_block_reason(
    host: str, addresses: list[str], is_blocked: Callable[[str], bool]
) -> tuple[str | None, list[str] | None]:
    """Why a request whose DNS answer is a fake-IP must be refused, with the
    verified real addresses to connect to when it must not be; ``(None, None)``
    when no fake-IP is present and ``(reason, None)`` on any refusal.

    ``is_blocked`` is the guard's own test without the fake-IP exemption. The
    caller must dial an address from the returned list — the fake-IP answer
    itself is never a safe target, since whatever maps it back re-resolves the
    hostname and could reach an address this check never saw.
    """
    if not any(is_fake_ip_exempt(ipaddress.ip_address(ip)) for ip in addresses):
        return None, None
    from src.utils.egress_guard import _candidate

    try:
        ipaddress.ip_address(_candidate(host.strip()))
    except ValueError:
        pass
    else:
        return f"Blocked fake-IP literal {host!r}: no hostname to check the real target of", None
    return await real_target_block_reason(host, is_blocked)


async def allow_fake_ip_url(url: str) -> bool:
    """Whether ``url`` failed upstream's strict ``pin_public_url`` only because
    its host resolved to a configured fake-IP whose real addresses pass
    ``guarded_fetch.resolve_guarded_ips``."""
    if not get_fake_ip_networks():
        return False
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return False
    if (
        parts.scheme not in ("http", "https")
        or parts.username
        or parts.password
        or not parts.hostname
    ):
        return False
    from src.utils.guarded_fetch import BlockedAddressError, resolve_guarded_ips

    try:
        await resolve_guarded_ips(parts.hostname, log_refusal=False)
    except BlockedAddressError:
        return False
    return True


def is_blocked_public_ip(raw_ip: str) -> bool:
    """Return True when ``raw_ip`` is NOT a public unicast IP (strict fail-closed)."""
    from src.utils.egress_guard import is_public_address

    addr = ipaddress.ip_address(str(raw_ip).strip().strip("[]"))
    return not is_public_address(addr)


def doh_real_public_ips_sync(host: str) -> tuple[str | None, list[str] | None]:
    """Synchronous DoH A+AAAA real public IP check (mirrors ``real_target_block_reason``)."""
    resolvers = get_fake_ip_real_resolvers()
    if not resolvers:
        return f"Blocked {host!r}: no network.fake_ip_real_resolver configured", None
    record_types = (("A", 1), ("AAAA", 28))
    errors: list[str] = []
    with httpx.Client(timeout=DOH_TIMEOUT_S) as client:
        for resolver in resolvers:
            found: list[str] = []
            complete = True
            for rtype, want in record_types:
                try:
                    resp = client.get(
                        resolver,
                        params={"name": host, "type": rtype},
                        headers={"accept": "application/dns-json"},
                    )
                    resp.raise_for_status()
                    body = resp.json()
                    if body.get("Status") != 0:
                        raise RuntimeError(f"DNS status {body.get('Status')}")
                    records = [
                        str(a["data"])
                        for a in (body.get("Answer") or [])
                        if isinstance(a, Mapping) and a.get("type") == want and a.get("data")
                    ]
                except Exception as exc:
                    errors.append(f"{resolver} {rtype}: {type(exc).__name__}: {exc}")
                    complete = False
                    continue
                for ip in records:
                    try:
                        if is_blocked_public_ip(ip):
                            return (
                                f"Blocked private/reserved real address {ip} for host {host!r}",
                                None,
                            )
                    except ValueError:
                        return (
                            f"Blocked {host!r}: resolver returned unparseable address {ip!r}",
                            None,
                        )
                found.extend(records)
            if complete and found:
                return None, list(dict.fromkeys(found))
            if complete:
                errors.append(f"{resolver}: no A/AAAA records")
    return (
        f"Blocked {host!r}: real address lookup failed ({'; '.join(errors)})",
        None,
    )


def _reject_localhost(host: str) -> None:
    cleaned = str(host or "").strip().lower().rstrip(".")
    if not cleaned or cleaned == "localhost" or cleaned.endswith(".localhost"):
        from src.utils.egress_guard import EgressBlockedError

        raise EgressBlockedError(f"Blocked host {host!r}")


def _check_non_fake_private_addresses(
    host: str, addresses: list[str], *, has_fake_ip_cfg: bool
) -> bool:
    """Reject any non-public, non-fake-IP address in ``addresses`` and report if any fake-IP matched.

    Configured ``fake_ip_cidrs`` are checked before ``is_public_address`` so addresses
    falling inside a configured fake-IP range always go through DoH verification even
    if the stdlib classifies them as global.
    """
    from src.utils.egress_guard import EgressBlockedError, is_public_address

    hits_fake_ip = False
    for ip in addresses:
        addr = ipaddress.ip_address(str(ip).strip().strip("[]"))
        if has_fake_ip_cfg and is_fake_ip_exempt(addr):
            hits_fake_ip = True
            continue
        if is_public_address(addr):
            continue
        raise EgressBlockedError(f"Blocked non-public address {ip} for host {host!r}")
    return hits_fake_ip


async def verify_resolved_public_ips_async(
    host: str,
    addresses: list[str],
) -> tuple[bool, list[str]]:
    """Verify resolved IP list under the single shared public+fake-IP rule (async).

    Any non-fake-IP private/reserved address in ``addresses`` is immediately refused even
    if another record in the same answer is a fake-IP. Returns
    ``(used_fake_ip_path, verified_public_ips)`` or raises ``EgressBlockedError``.
    """
    from src.utils.egress_guard import EgressBlockedError

    _reject_localhost(host)
    if not addresses:
        raise EgressBlockedError(f"DNS returned no addresses for {host!r}")
    has_fake_ip_cfg = bool(get_fake_ip_networks())
    hits_fake_ip = _check_non_fake_private_addresses(
        host, addresses, has_fake_ip_cfg=has_fake_ip_cfg
    )
    if hits_fake_ip:
        reason, real_ips = await fake_ip_block_reason(host, addresses, is_blocked_public_ip)
        if reason or not real_ips:
            raise EgressBlockedError(reason or f"Blocked fake-IP target {host!r}")
        return True, list(dict.fromkeys(real_ips))

    return False, list(dict.fromkeys(addresses))


async def verify_pinned_ips(
    host: str,
    ips: list[str],
    allowed_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (),
) -> list[str]:
    """Verify real addresses via DoH when ``pin_public_url`` resolved a configured fake-IP.

    Returns ``ips`` unchanged when ``network.fake_ip_cidrs`` is empty or none of
    ``ips`` hit a configured fake-IP range outside the caller's
    ``allowed_networks`` (an operator-listed range is trusted as listed). Only
    fake-IP ranges the strict resolver admits as public (such as 28.0.0.0/8)
    reach here; a non-global range like 198.18.0.0/15 is already refused
    upstream. When a fake-IP matches, returns the
    DoH-verified real public addresses to pin instead, or raises
    ``EgressBlockedError`` when any real address is non-public, DoH lookup fails,
    or ``host`` is a fake-IP literal.
    """
    if not ips or not get_fake_ip_networks():
        return ips
    from src.utils.egress_guard import _listed

    if not any(
        is_fake_ip_exempt(addr) and not _listed(addr, allowed_networks)
        for addr in (ipaddress.ip_address(str(ip).strip().strip("[]")) for ip in ips)
    ):
        return ips
    _, real_ips = await verify_resolved_public_ips_async(host, ips)
    return real_ips


def verify_resolved_public_ips_sync(
    host: str,
    addresses: list[str],
) -> tuple[bool, list[str]]:
    """Verify resolved IP list under the single shared public+fake-IP rule (sync)."""
    from src.utils.egress_guard import EgressBlockedError, _candidate

    _reject_localhost(host)
    if not addresses:
        raise EgressBlockedError(f"DNS returned no addresses for {host!r}")
    has_fake_ip_cfg = bool(get_fake_ip_networks())
    hits_fake_ip = _check_non_fake_private_addresses(
        host, addresses, has_fake_ip_cfg=has_fake_ip_cfg
    )
    if hits_fake_ip:
        try:
            ipaddress.ip_address(_candidate(host.strip()))
        except ValueError:
            pass
        else:
            raise EgressBlockedError(f"Blocked fake-IP literal {host!r}")
        reason, real_ips = doh_real_public_ips_sync(host)
        if reason or not real_ips:
            raise EgressBlockedError(reason or f"Blocked fake-IP target {host!r}")
        return True, list(dict.fromkeys(real_ips))

    return False, list(dict.fromkeys(addresses))


async def resolve_verified_public_ips_async(
    host: str,
    *,
    port: int = 443,
    executor: Any = None,
    resolver: Callable[..., Any] | None = None,
) -> tuple[bool, list[str]]:
    """Single shared public+fake-IP resolver (async) reusing upstream ``egress_guard.resolve_public_ips``.

    Returns ``(used_fake_ip_path, verified_public_ips)``, raising ``EgressResolutionError``
    on DNS lookup failure or ``EgressBlockedError`` on any private/reserved address.
    """
    from src.utils import egress_guard

    if resolver is not None:
        # ``resolver`` is upstream's strict lookup: its answer and its refusals
        # stand, except that a configured fake-IP in either is rechecked here.
        try:
            addresses = await resolver(host, port=port)
        except egress_guard.EgressBlockedError as strict:
            if isinstance(strict, egress_guard.EgressResolutionError) or not get_fake_ip_networks():
                raise
            try:
                return await resolve_verified_public_ips_async(host, port=port, executor=executor)
            except egress_guard.EgressResolutionError:
                raise
            except egress_guard.EgressBlockedError as exc:
                raise egress_guard.EgressBlockedError(f"{strict} ({exc})") from None
        reason, real_ips = await fake_ip_block_reason(host, addresses, is_blocked_public_ip)
        if reason:
            raise egress_guard.EgressBlockedError(reason)
        if real_ips is not None:
            return True, list(dict.fromkeys(real_ips))
        return False, list(dict.fromkeys(addresses))

    _reject_localhost(host)
    addresses = await egress_guard.resolve_public_ips(
        host, port=port, allow_non_global=True, executor=executor
    )
    return await verify_resolved_public_ips_async(host, addresses)


def resolve_verified_public_ips_sync(
    host: str,
    *,
    port: int = 443,
) -> tuple[bool, list[str]]:
    """Single shared public+fake-IP resolver (sync) reusing upstream ``egress_guard.resolve_public_ips_sync``."""
    from src.utils import egress_guard

    _reject_localhost(host)
    addresses = egress_guard.resolve_public_ips_sync(
        host, port=port, allow_non_global=True
    )
    return verify_resolved_public_ips_sync(host, addresses)
