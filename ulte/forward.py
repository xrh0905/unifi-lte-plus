"""GRE inner endpoint and IPv4 uplink. Runs with CAP_NET_ADMIN in the WWAN namespace."""

import re
import signal
import subprocess
import sys
from contextlib import suppress
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path

if __package__:
    from .nethelper import DEV, IP, NFT, Tunnel, command, ip_json, serve
    from .shaping import Shaper
else:
    # The installed helper is started using python3 -I -S, without site packages.
    sys.path.append(str(Path(__file__).resolve().parent))
    from nethelper import DEV, IP, NFT, Tunnel, command, ip_json, serve
    from shaping import Shaper

TABLE = "ulte_wwan"
ROUTES = "47600"
PREF = 17600


def address(value):
    ip = IPv4Address(value)
    if (
        ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or int(ip) < 2**24
    ):
        raise ValueError("invalid_uplink_address")
    return str(ip)


def rules(t, wwan, source, dns, mss):
    """No proxy replies. Translate DNS to the carrier and SNAT only on the observed uplink."""
    fwd = f'iifname "{DEV}" oifname "{wwan}" ip saddr {t.peer}'
    rev = f'iifname "{wwan}" oifname "{DEV}" ip daddr {t.peer} ct state established,related'
    clamp = (
        f"tcp flags & (syn|rst) == syn tcp option maxseg size > {mss} tcp option maxseg size set {mss}"
    )
    dns_rule = (
        f'add rule inet {TABLE} dns iifname "{DEV}" ip daddr {t.local} '
        f"meta l4proto {{ udp,tcp }} th dport 53 counter dnat ip to {dns}"
        if dns
        else ""
    )
    return f"""
create table inet {TABLE}
add chain inet {TABLE} early {{ type filter hook prerouting priority -310; policy accept; }}
add rule inet {TABLE} early iifname "{DEV}" ip saddr {t.peer} accept
add rule inet {TABLE} early iifname "{DEV}" counter drop
add rule inet {TABLE} early iifname != "{wwan}" ip daddr {t.local} counter drop
add chain inet {TABLE} dns {{ type nat hook prerouting priority dstnat; policy accept; }}
{dns_rule}
add chain inet {TABLE} input {{ type filter hook input priority -10; policy accept; }}
add rule inet {TABLE} input iifname "{DEV}" ip daddr {t.local} icmp type echo-request counter accept
add rule inet {TABLE} input iifname "{DEV}" counter drop
add rule inet {TABLE} input iifname "{wwan}" ct state established,related accept
add rule inet {TABLE} input iifname "{wwan}" counter drop
add chain inet {TABLE} saving
add chain inet {TABLE} transit {{ type filter hook forward priority -310; policy accept; }}
add rule inet {TABLE} transit jump saving
add rule inet {TABLE} transit {fwd} {clamp}
add rule inet {TABLE} transit {rev} {clamp}
add rule inet {TABLE} transit {fwd} ct state new,established,related counter accept
add rule inet {TABLE} transit {rev} counter accept
add rule inet {TABLE} transit iifname {{ "{DEV}", "{wwan}" }} counter drop
add rule inet {TABLE} transit oifname {{ "{DEV}", "{wwan}" }} counter drop
add chain inet {TABLE} egress {{ type filter hook output priority -10; policy accept; }}
add rule inet {TABLE} egress oifname "{DEV}" ip saddr {t.local} ip daddr {t.peer} icmp type {{ echo-reply,destination-unreachable,time-exceeded }} accept
add rule inet {TABLE} egress oifname "{DEV}" counter drop
add rule inet {TABLE} egress ip saddr {t.local} counter drop
add chain inet {TABLE} outbound {{ type nat hook postrouting priority srcnat; policy accept; }}
add rule inet {TABLE} outbound {fwd} counter snat ip to {source}
"""


def interface(name):
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,14}", name) or name in ("lo", DEV):
        raise ValueError("invalid_wwan")
    return name


class Forward:
    def __init__(self, wwan, token):
        if not re.fullmatch("ulte-[0-9a-f]{24}", token):
            raise ValueError("invalid_token")
        self.pinned = None if wwan == "-" else interface(wwan)
        self.wwan = self.pinned
        self.token = token
        self.current = None
        self.undo = []
        self.saved = {}
        self.guarded = False
        self.shaper = None

    def _link(self):
        for link in ip_json("-d", "-s", "link", "show"):
            if (
                link["ifname"] == DEV
                and link.get("ifalias") == self.token
                and link.get("linkinfo", {}).get("info_kind") == "gre"
            ):
                return link
        return None

    def _setting(self, iface, name, value):
        path = Path("/proc/sys/net/ipv4/conf") / iface / name
        before = path.read_text().strip()
        if before != value:
            path.write_text(value)
            if iface != DEV:
                self.saved[path] = (before, value)

    def _add(self, kind, *args):
        command(IP, "-4", kind, "add", *args)
        self.undo.append((IP, "-4", kind, "del", *args))

    def clear(self):
        # Drop the input interface before changing routing or removing guards.
        self.current = None
        if self.shaper:
            self.shaper.clear()
            self.shaper = None
        if self._link():
            command(IP, "link", "del", "dev", DEV)
        if self.saved:
            current = next(
                (i["ifindex"] for i in ip_json("link", "show") if i["ifname"] == self.wwan), None
            )
            if current == self.wwan_index:
                for path, (before, written) in self.saved.items():
                    with suppress(OSError):
                        if path.read_text().strip() == written:
                            path.write_text(before)
            self.saved.clear()
        while self.undo:
            with suppress(subprocess.CalledProcessError):
                command(*self.undo.pop())
        if self.guarded:
            command(NFT, "delete", "table", "inet", TABLE)
            self.guarded = False

    def _setup(self, t, uplink, mtu):
        w = interface(uplink.get("interface", self.pinned))
        if self.pinned and self.pinned != w:
            raise ValueError("wrong_wwan")
        self.wwan = w
        source = address(uplink["ip"])
        gateway = address(uplink["gateway"]) if uplink.get("gateway") else None
        dns = address(uplink["dns"]) if uplink.get("dns") else None
        [device] = ip_json("-4", "address", "show", "dev", w)
        self.wwan_index = device["ifindex"]
        ip = next(
            (a for a in device["addr_info"] if a["local"] == source and a["scope"] == "global"), None
        )
        if not ip or "UP" not in device["flags"]:
            raise ValueError("wwan_unavailable")
        local = IPv4Interface(f"{source}/{ip['prefixlen']}").network
        if any(IPv4Address(k) in local for k in (t.local, t.peer)) or dns in (t.local, t.peer, source):
            raise ValueError("route_conflict")
        if gateway and IPv4Address(gateway) not in local and local.prefixlen != 32:
            raise ValueError("invalid_gateway")
        for entry in ip_json("-4", "route", "show", "table", "all"):
            dst = entry.get("dst", "default")
            if str(entry.get("table")) == ROUTES:
                raise ValueError("routing_table_in_use")
            if dst != "default" and any(
                IPv4Address(k) in IPv4Network(dst, strict=False) for k in (t.local, t.peer)
            ):
                raise ValueError("route_conflict")
        if any(
            PREF <= r.get("priority", 0) <= PREF + 2 or str(r.get("table")) == ROUTES
            for r in ip_json("-4", "rule")
        ):
            raise ValueError("policy_conflict")
        if not 600 <= mtu <= 65535 or not 600 <= device["mtu"] <= 65535:
            raise ValueError("invalid_mtu")
        self.mss = min(mtu - 40, device["mtu"] - 40, 1436)
        command(NFT, "-f", "-", data=rules(t, w, source, dns, self.mss))
        self.guarded = True
        command(IP, "-4", "address", "add", t.local, "peer", f"{t.peer}/32", "dev", DEV)
        command(IP, "link", "set", "dev", DEV, "mtu", str(mtu))
        # A terminal route keeps policy lookups from falling through to the
        # wired default even when the kernel removes the WWAN device route.
        self._add("route", "unreachable", "default", "metric", "32767", "table", ROUTES)
        via = ["via", gateway] if gateway else []
        flags = ["onlink"] if gateway else []
        self._add("route", "default", *via, "dev", w, *flags, "metric", "1", "table", ROUTES)
        command(IP, "link", "set", "dev", DEV, "up")
        self._add("route", t.peer + "/32", "dev", DEV, "table", ROUTES)
        self._add("rule", "pref", str(PREF), "iif", DEV, "lookup", ROUTES)
        self._add("rule", "pref", str(PREF + 1), "iif", w, "to", t.peer + "/32", "lookup", ROUTES)
        self._add("rule", "pref", str(PREF + 2), "from", source + "/32", "lookup", ROUTES)
        # Do not enable forwarding on any other interface.
        self._setting(DEV, "forwarding", "1")
        self._setting(w, "forwarding", "1")
        self._setting(w, "rp_filter", "2")

    def check_connectivity(self):
        """One explicit, WWAN-bound probe. Neither a failure nor a missing tool changes routing."""
        if not self.current or not self._link():
            return None
        uplink = self.current["uplink"]
        source, dns = uplink["ip"], uplink.get("dns")
        if not dns:
            return None
        try:
            # The source rule and unreachable fallback prevent resolver or
            # probe traffic from escaping through the host's wired default.
            [route] = ip_json("-4", "route", "get", dns, "from", source)
            if route.get("dev") != self.wwan:
                return None
            result = command(
                "/usr/bin/dig",
                "-r",
                "-4",
                "-b",
                source,
                "@" + dns,
                "ping.ui.com.",
                "A",
                "+short",
                "+time=2",
                "+tries=1",
            )
            target = next(
                (
                    str(addr)
                    for line in result.splitlines()
                    if re.fullmatch(r"[0-9.]+", line)
                    and (addr := IPv4Address(line)).is_global
                    and not addr.is_multicast
                ),
                None,
            )
            if not target:
                return None
            [route] = ip_json("-4", "route", "get", target, "from", source)
            if route.get("dev") != self.wwan:
                return None
            command(
                "/usr/bin/ping", "-4", "-n", "-I", source, "-I", self.wwan, "-c", "1", "-W", "2", target
            )
            return True
        except subprocess.CalledProcessError as exc:
            return False if exc.cmd[0] == "/usr/bin/ping" and exc.returncode == 1 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def configure(self, cfg):
        if cfg == {"check": True}:
            return {"reachable": self.check_connectivity()}
        if cfg is None:
            self.clear()
            return {"state": "waiting"}
        link = self._link()
        if not link:
            raise ValueError("tunnel_missing")
        cfg = dict(cfg)
        shaping = cfg.pop("shaping", {})
        t = Tunnel.create(cfg["local"], str(cfg["prefix"]), cfg["peer"])
        if self.current is None:
            if "UP" in link["flags"]:
                raise ValueError("unexpected_link")
            self._setup(t, cfg["uplink"], cfg["mtu"])
            self.current = cfg
            link = self._link()
        if self.current != cfg or not link or "UP" not in link["flags"]:
            raise ValueError("tunnel_changed")
        [dev] = ip_json("-4", "address", "show", "dev", self.wwan)
        if (
            "UP" not in dev["flags"]
            or self.wwan_index != dev["ifindex"]
            or not any(a["local"] == cfg["uplink"]["ip"] for a in dev["addr_info"])
        ):
            raise ValueError("wwan_changed")
        stats = link["stats64"]
        if not self.shaper:
            self.shaper = Shaper(
                TABLE,
                self.token,
                self.wwan,
                {
                    "tx": (self.wwan, self.wwan_index, dev["mtu"]),
                    "rx": (DEV, link["ifindex"], link["mtu"]),
                },
            )
        return {
            "state": "up",
            "shaping": self.shaper.apply(shaping),
            "mode": "forward",
            "interface": DEV,
            "wwan": self.wwan,
            "mss": self.mss,
            "local": t.local,
            "peer": t.peer,
            "prefix": t.prefix,
            "mtu": link["mtu"],
            "rx": stats["rx"]["packets"],
            "tx": stats["tx"]["packets"],
            "rx_bytes": stats["rx"]["bytes"],
            "tx_bytes": stats["tx"]["bytes"],
        }


if __name__ == "__main__":
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)
    serve(Forward(sys.argv[1], sys.argv[2]))
