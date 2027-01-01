"""Whether a request stays within the operator's own network.

Installations that are only reachable at home often have no certificate, and the
mobile apps may sign in to those over plain http. Public addresses keep needing
https. The address and name rules are the ones the mobile apps apply before they
connect, so app and server agree on what "own network" means.

Nothing a client sends can widen the answer. The address of the connection itself
has to be local, and every Host and forwarding header that is present has to be
local as well: those headers can only turn a yes into a no. That also covers a
reverse proxy, whose own address is local but which reports the real client.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Mapping
from urllib.parse import urlsplit


_OWN_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "::1/128",
        "fe80::/10",
        "fc00::/7",
    )
)

# ".home.arpa" is spelled out for readers; ".arpa" as a whole stays public.
_OWN_NAME_SUFFIXES = (
    ".local",
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".localdomain",
    ".fritz.box",
    ".localhost",
)

_NAME_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
# A last label like this makes browsers and resolvers read a name as an IPv4
# address ("134744072" and "0x08080808" are both 8.8.8.8).
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")

_CLIENT_ADDRESS_HEADERS = (
    "X-Forwarded-For",
    "X-Original-Forwarded-For",
    "X-Real-IP",
    "X-Client-IP",
    "X-Cluster-Client-IP",
    "X-DiscVault-Client-IP",
    "CF-Connecting-IP",
    "True-Client-IP",
    "Fastly-Client-IP",
    "Fly-Client-IP",
    "X-Azure-ClientIP",
)


def _parse_address(value: str) -> Any:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _own_address(address: Any) -> bool:
    return address is not None and any(address in network for network in _OWN_NETWORKS)


def _without_port(value: str) -> str:
    """``host``, ``host:port``, ``[v6]:port`` or a bare IPv6 address to its host."""

    text = value.strip().strip('"').strip()
    if text.count(":") > 1 and not text.startswith("["):
        return text
    try:
        parts = urlsplit(f"//{text}")
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError:
        return ""
    if parts.username is not None or parts.path or parts.query or parts.fragment:
        return ""
    return parts.hostname or ""


def host_is_own_network(value: Any) -> bool:
    """Whether a Host header value names something on the own network."""

    host = _without_port(str(value or "")).lower()
    address = _parse_address(host)
    if address is not None:
        return _own_address(address)
    host = host.removesuffix(".")
    labels = host.split(".")
    if not all(_NAME_LABEL.fullmatch(label) for label in labels):
        return False
    if _NUMERIC_LABEL.fullmatch(labels[-1]):
        return False
    return len(labels) == 1 or host.endswith(_OWN_NAME_SUFFIXES)


def _listed(value: Any) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def request_is_within_own_network(
    *,
    remote_addr: Any,
    host: Any,
    headers: Mapping[str, str],
) -> bool:
    if not _own_address(_parse_address(str(remote_addr or "").strip())):
        return False

    hosts = [str(host or ""), *_listed(headers.get("X-Forwarded-Host"))]
    clients: list[str] = []
    for header in _CLIENT_ADDRESS_HEADERS:
        clients.extend(_listed(headers.get(header)))
    for element in _listed(headers.get("Forwarded")):
        for pair in element.split(";"):
            key, _, value = pair.partition("=")
            if key.strip().lower() == "for":
                clients.append(value)
            elif key.strip().lower() == "host":
                hosts.append(value)

    return all(host_is_own_network(item) for item in hosts) and all(
        _own_address(_parse_address(_without_port(item))) for item in clients
    )
