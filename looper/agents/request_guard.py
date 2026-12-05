"""Keep the local API to the dashboard and local clients.

The server runs agents that execute code: a task's Workers run Claude with
every permission. A web page open in the user's browser must therefore not be
able to drive it. Browsers send ``Origin`` on cross-site requests, so a request
whose Origin is not the server's own is refused. When the server listens on a
loopback address, the ``Host`` must name a loopback address too; that defeats
DNS rebinding, where an attacker's name resolves to 127.0.0.1 and the page
becomes "same origin". A server that listens beyond loopback accepts IP addresses, ``localhost``, the host of
``public_url`` and the names in ``[server] allowed_hosts``; any other name is refused. Clients that are not browsers (curl, the CLI) send no
Origin and are unaffected.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
import urllib.parse

_LOOPBACK_NAMES = frozenset({"localhost"})


def ip_address(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """``host`` as an address (an IPv4-mapped IPv6 one as its IPv4 form, a zone id dropped), or None for a name."""
    try:
        address = ipaddress.ip_address((host or "").partition("%")[0])
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def is_loopback(hostname: str) -> bool:
    if hostname in _LOOPBACK_NAMES:
        return True
    address = ip_address(hostname)
    return address is not None and address.is_loopback


def hostname(authority: str) -> str:
    """The host of a ``Host`` header value such as ``localhost:8767`` or ``[::1]:8767``."""
    return (urllib.parse.urlsplit(f"//{authority}").hostname or "").lower()


def refusal(headers: dict[str, str], *, bind_host: str, public_host: str | None = None,
            allowed_hosts: Iterable[str] = ()) -> str | None:
    """Why a request must be refused, or ``None`` to serve it.

    ``headers`` are the request headers with lower-case names; ``bind_host`` is the address the server listens on,
    ``public_host`` the host of ``[server] public_url`` and ``allowed_hosts`` the file-only list of more names.
    """
    host = headers.get("host", "")
    if host:
        name = hostname(host)
        known = {n.lower() for n in (public_host, *allowed_hosts) if n}
        if is_loopback(bind_host):
            if not is_loopback(name) and name not in known:
                return f"host {host!r} is not this server"
        elif not (is_loopback(name) or ip_address(name) is not None or name in known
                  or name == bind_host.strip().lower()):
            # An IP address needs no list: DNS rebinding goes through a name, and a name that is not ours is refused.
            return f"host {host!r} is not this server: add it to [server] allowed_hosts"
    origin = headers.get("origin")
    if origin is not None and urllib.parse.urlsplit(origin).netloc.lower() != host.lower():
        return f"cross-origin request from {origin!r} refused"
    return None
