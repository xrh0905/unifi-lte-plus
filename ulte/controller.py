"""Explicit Layer 3 adoption endpoint. Automatic discovery stays LAN-only."""

import asyncio
import re
import socket
from dataclasses import dataclass
from ipaddress import IPv4Address
from urllib.parse import urlsplit

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def allowed(address, lan):
    ip = IPv4Address(address)
    return not (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or int(ip) < 2**24
        or ip == IPv4Address(lan.ip)
        or ip in (lan.network.broadcast_address, lan.network.network_address)
    )


@dataclass(frozen=True)
class InformTarget:
    host: str
    port: int
    scheme: str

    @classmethod
    def parse(cls, value, lan):
        if not isinstance(value, str) or len(value) > 350:
            raise ValueError("invalid_inform_url")
        text = value.strip().removeprefix("set-inform ").strip()
        if not re.fullmatch(r"[A-Za-z0-9.:\-/]+", text):
            raise ValueError("invalid_inform_url")
        url = urlsplit(text if "://" in text else "http://" + text)
        host = url.hostname or ""
        if (
            url.scheme not in ("http", "https")
            or url.path not in ("", "/", "/inform", "/inform/")
            or not host
            or url.netloc.endswith(":")
            or len(host) > 253
            or not all(LABEL.fullmatch(label) for label in host.split("."))
            or host == "localhost"
            or host.endswith(".localhost")
        ):
            raise ValueError("invalid_inform_url")
        if re.fullmatch(r"[0-9.]+", host) and not allowed(host, lan):
            raise ValueError("invalid_inform_url")
        if url.port == 0:
            raise ValueError("invalid_inform_url")
        return cls(host, url.port or (443 if url.scheme == "https" else 8080), url.scheme)

    @property
    def authority(self):
        return f"{self.host}:{self.port}"

    def url(self, address=None):
        return f"{self.scheme}://{address or self.host}:{self.port}/inform"

    async def resolve(self, lan):
        try:
            records = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    self.host, self.port, family=socket.AF_INET, type=socket.SOCK_STREAM
                ),
                5,
            )
        except OSError:
            raise ConnectionError("controller_dns") from None
        ips = dict.fromkeys(addr[0] for *_, addr in records if allowed(addr[0], lan))
        if not ips:
            raise ConnectionError("controller_dns")
        return list(ips)[:4]
