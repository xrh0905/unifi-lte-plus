"""Privileged Linux GRE endpoint. Standalone stdlib script, never imports the application."""

import json
import os
import re
import signal
import subprocess
import sys
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address, IPv4Interface, IPv4Network

DEV = "ulte-gre"
TABLE = "ulte_mock"
IP = "/usr/sbin/ip"
NFT = "/usr/sbin/nft"


def command(*argv, data=None):
    return subprocess.run(
        argv, check=True, text=True, input=data, timeout=5, capture_output=True
    ).stdout


def ip_json(*args):
    return json.loads(command(IP, "-j", *args))


@dataclass(frozen=True)
class Lan:
    name: str
    ip: str
    prefix: int
    gateway: str
    mac: str
    mtu: int

    @property
    def network(self):
        return IPv4Network(f"{self.ip}/{self.prefix}", strict=False)


def read_lan(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", name):
        raise ValueError("invalid interface")
    [link] = ip_json("address", "show", "dev", name)
    info = next(
        (
            x
            for x in link["addr_info"]
            if x["family"] == "inet" and x["scope"] == "global" and not x.get("secondary")
        ),
        None,
    )
    if not info or "UP" not in link["flags"]:
        raise ValueError("LAN address missing")
    routes = ip_json("-4", "route", "show", "default", "dev", name)
    gateway = min(routes, key=lambda r: r.get("metric", 0), default={}).get("gateway", "")
    return Lan(name, info["local"], info["prefixlen"], gateway, link["address"], link["mtu"])


@dataclass(frozen=True)
class Tunnel:
    local: str
    prefix: int
    peer: str

    @classmethod
    def create(cls, address, mask, peer=None):
        if not isinstance(address, str) or not isinstance(mask, str) or not mask:
            raise ValueError("missing_tunnel")
        try:
            interface = IPv4Interface(f"{address}/{mask}")
        except ValueError:
            raise ValueError("invalid_tunnel") from None
        net, local = interface.network, interface.ip
        if mask not in (str(net.netmask), str(net.prefixlen)) or net.prefixlen > 31:
            raise ValueError("invalid_mask")
        if peer is None:
            if net.prefixlen not in (30, 31):
                raise ValueError("ambiguous_peer")
            peer = next(addr for addr in net.hosts() if addr != local)
        remote = IPv4Address(peer)
        if local == remote or remote not in net:
            raise ValueError("invalid_peer")
        for addr in (local, remote):
            if (
                addr.is_multicast
                or addr.is_loopback
                or addr.is_link_local
                or addr.is_reserved
                or int(addr) < 2**24
            ):
                raise ValueError("unsafe_endpoint")
            if net.prefixlen < 31 and addr in (net.network_address, net.broadcast_address):
                raise ValueError("invalid_endpoint")
        return cls(str(local), net.prefixlen, str(remote))


def guard(t):
    # Only the inner pair may exchange unfragmented IPv4 ICMP echo. Start before the device exists.
    pair = f"ip saddr {t.peer} ip daddr {t.local} ip frag-off & 0x3fff == 0 icmp type echo-request"
    return f"""
create table inet {TABLE}
add chain inet {TABLE} early {{ type filter hook prerouting priority -310; policy accept; }}
add rule inet {TABLE} early iifname "{DEV}" {pair} counter accept
add rule inet {TABLE} early iifname "{DEV}" counter drop
add rule inet {TABLE} early ip daddr {t.local} counter drop
add chain inet {TABLE} input {{ type filter hook input priority -10; policy accept; }}
add rule inet {TABLE} input iifname "{DEV}" {pair} counter accept
add rule inet {TABLE} input iifname "{DEV}" counter drop
add chain inet {TABLE} transit {{ type filter hook forward priority -310; policy accept; }}
add rule inet {TABLE} transit iifname "{DEV}" counter drop
add rule inet {TABLE} transit oifname "{DEV}" counter drop
add chain inet {TABLE} egress {{ type filter hook output priority -10; policy accept; }}
add rule inet {TABLE} egress oifname "{DEV}" ip saddr {t.local} ip daddr {t.peer} icmp type echo-reply counter accept
add rule inet {TABLE} egress oifname "{DEV}" counter drop
add rule inet {TABLE} egress ip saddr {t.local} counter drop
"""


class Endpoint:
    def __init__(self, name, remote=None, *, transfer=None):
        self.name = name
        self.remote = str(IPv4Address(remote)) if remote else None
        self.transfer = transfer
        self.current = None
        self.guarded = False
        self.ifindex = None

    def outer(self, lan):
        if not self.remote:
            return lan.gateway
        remote = IPv4Address(self.remote)
        if (
            remote == IPv4Address(lan.ip)
            or remote.is_loopback
            or remote.is_multicast
            or remote.is_reserved
            or remote.is_link_local
            or int(remote) < 2**24
            or remote in (lan.network.broadcast_address, lan.network.network_address)
        ):
            raise ValueError("invalid_outer_peer")
        [route] = ip_json("-4", "route", "get", self.remote, "from", lan.ip)
        if route.get("dev") != lan.name or route.get("type", "unicast") != "unicast":
            raise ValueError("wrong_outer_route")
        return self.remote

    def check_routes(self, lan, t):
        if not self.remote and (not lan.gateway or IPv4Address(lan.gateway) not in lan.network):
            raise ValueError("missing_gateway")
        if lan.mtu < 600:
            raise ValueError("invalid_mtu")
        # Install a peer-only host route. Do not shadow even a non-default route in another table.
        for route in ip_json("-4", "route", "show", "table", "all"):
            dst = route.get("dst", "default")
            if dst == "default":
                continue
            network = IPv4Network(dst, strict=False)
            if any(IPv4Address(address) in network for address in (t.local, t.peer)):
                raise ValueError("route_conflict")

    def index(self):
        return next(
            (link["ifindex"] for link in ip_json("link", "show") if link["ifname"] == DEV), None
        )

    def clear(self):
        self.current = None
        if self.ifindex is not None:
            if self.index() == self.ifindex:
                command(IP, "link", "del", "dev", DEV)
            self.ifindex = None
        if self.guarded:
            command(NFT, "delete", "table", "inet", TABLE)
            self.guarded = False

    def configure(self, cfg):
        if cfg is None:
            self.clear()
            return {"state": "waiting"}
        t = Tunnel.create(cfg["local"], str(cfg["prefix"]), cfg["peer"])
        lan = read_lan(self.name)
        outer = self.outer(lan)
        if outer in (t.local, t.peer):
            raise ValueError("invalid_outer_peer")
        if self.current != (lan, t) or self.index() != self.ifindex:
            self.clear()
            self.check_routes(lan, t)
            if self.index() is not None:
                raise ValueError("interface_conflict")
            if not self.transfer:
                command(NFT, "-f", "-", data=guard(t))
                self.guarded = True
            try:
                command(
                    IP,
                    "link",
                    "add",
                    "name",
                    DEV,
                    "type",
                    "gre",
                    "local",
                    lan.ip,
                    "remote",
                    outer,
                    "dev",
                    lan.name,
                    "ttl",
                    "255",
                )
                self.ifindex = self.index()
                # IPv6 is not part of the lab endpoint. Disable address generation on this link alone.
                command(IP, "link", "set", "dev", DEV, "addrgenmode", "none")
                if self.transfer:
                    # Move the unnumbered, DOWN device. Linux keeps its outer
                    # socket in the LAN namespace. Only the WWAN helper raises it.
                    pid, token = self.transfer
                    command(IP, "link", "set", "dev", DEV, "alias", token)
                    if pid:
                        command(IP, "link", "set", "dev", DEV, "netns", str(pid))
                    self.ifindex = None
                    return {
                        "state": "ready",
                        "outer_local": lan.ip,
                        "outer_peer": outer,
                        "mtu": lan.mtu - 24,
                    }
                command(IP, "-4", "address", "add", t.local, "peer", f"{t.peer}/32", "dev", DEV)
                command(IP, "link", "set", "dev", DEV, "mtu", str(lan.mtu - 24), "up")
                self.current = (lan, t)
            except BaseException:
                self.clear()
                raise
        [link] = ip_json("-s", "link", "show", "dev", DEV)
        stats = link["stats64"]
        return dict(
            state="up",
            interface=DEV,
            outer_local=lan.ip,
            outer_peer=outer,
            **asdict(t),
            mtu=link["mtu"],
            rx=stats["rx"]["packets"],
            tx=stats["tx"]["packets"],
            rx_bytes=stats["rx"]["bytes"],
            tx_bytes=stats["tx"]["bytes"],
        )


def serve(endpoint):
    os.close(0)
    # fd 1 is a private duplex socket connected to the unprivileged parent. EOF tears everything down.
    with os.fdopen(os.dup(1), "rb") as pipe:
        try:
            print(json.dumps({"state": "waiting", "pid": os.getpid()}), flush=True)
            while line := pipe.readline(1024):
                if not line.endswith(b"\n"):
                    break
                try:
                    reply = endpoint.configure(json.loads(line))
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    IndexError,
                    subprocess.SubprocessError,
                    OSError,
                ) as exc:
                    endpoint.clear()
                    error = str(exc) if re.fullmatch("[a-z_]{1,32}", str(exc)) else type(exc).__name__
                    reply = {"state": "error", "error": error}
                print(json.dumps(reply), flush=True)
        finally:
            endpoint.clear()


if __name__ == "__main__":
    # Parent handles foreground signals, including during a netlink operation.
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)
    read_lan(sys.argv[1])
    remote = None if len(sys.argv) < 3 or sys.argv[2] == "-" else sys.argv[2]
    transfer = (int(sys.argv[3]), sys.argv[4]) if len(sys.argv) == 5 else None
    serve(Endpoint(sys.argv[1], remote, transfer=transfer))
