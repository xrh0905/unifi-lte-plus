"""Owned egress queues and a GRE-only policer. Runs inside the stdlib WWAN helper."""

import json
import socket
import subprocess
from contextlib import suppress

if __package__:
    from .nethelper import DEV, NFT, command
else:
    from nethelper import DEV, NFT, command

TC = "/usr/sbin/tc"
ERRORS = (
    OSError,
    subprocess.SubprocessError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
)


def root_queue(dev):
    queues = json.loads(command(TC, "-j", "qdisc", "show", "dev", dev))
    # Don't displace a configured child of a default multiqueue root either.
    root = next((q for q in queues if q.get("root")), None)
    if (
        root
        and root["handle"] == "0:"
        and all(q["handle"] == "0:" or q["kind"] in ("ingress", "clsact") for q in queues)
    ):
        return None
    if not root:
        raise ValueError("unknown_root")
    return root


def queue_args(kind, rate, mtu):
    if kind == "cake":
        return ["cake", "bandwidth", f"{rate}kbit"]
    # Allow at least 10ms of traffic even on kernels with HZ=100.
    burst = max(2 * mtu, (rate * 125 + 99) // 100)
    return ["tbf", "rate", f"{rate}kbit", "burst", str(burst), "latency", "50ms"]


def matches_rate(root, kind, rate):
    field = "bandwidth" if kind == "cake" else "rate"
    return root["options"].get(field) == rate * 125


class Shaper:
    def __init__(self, table, token, wwan, devices):
        self.table = table
        self.handle = f"{1 + int(token[-4:], 16) % 0x7FFE:x}:"
        self.devices = devices  # direction -> (name, ifindex, mtu)
        self.paths = {"tx": (DEV, wwan), "rx": (wwan, DEV)}
        self.owned = {}
        self.policy = {}
        self.applied = {}
        self.policing = False

    def _queue(self, direction):
        name, index, _ = self.devices[direction]
        if socket.if_nametoindex(name) != index:
            raise ValueError("interface_changed")
        root = root_queue(name)
        if not root or (root["kind"], root["handle"]) != (self.owned.get(direction), self.handle):
            self.owned.pop(direction, None)
        return root

    def _remove(self, direction):
        if direction not in self.owned:
            return
        self._queue(direction)
        if direction in self.owned:
            name = self.devices[direction][0]
            command(TC, "qdisc", "del", "dev", name, "root", "handle", self.handle)
            self.owned.pop(direction)

    def clear(self):
        # The enclosing Forward also deletes the whole private nft table.
        for direction in tuple(self.owned):
            with suppress(*ERRORS):
                self._remove(direction)

    def _select(self, direction, rate):
        name, _, mtu = self.devices[direction]
        if not rate:
            self._remove(direction)
            return None, None
        try:
            root = self._queue(direction)
        except ERRORS:
            if direction in self.owned:
                raise
            return "nftables", "tc_unavailable"
        if root and direction not in self.owned:
            return "nftables", "queue_in_use"
        if self.owned.get(direction) == "tbf":
            self._remove(direction)
        for kind in ("cake", "tbf"):
            try:
                op = "change" if direction in self.owned else "add"
                command(
                    TC,
                    "qdisc",
                    op,
                    "dev",
                    name,
                    "root",
                    "handle",
                    self.handle,
                    *queue_args(kind, rate, mtu),
                )
                self.owned[direction] = kind
                root = self._queue(direction)
                if direction in self.owned and matches_rate(root, kind, rate):
                    return kind, None if kind == "cake" else "cake_unavailable"
            except ERRORS:
                pass
            self._remove(direction)
        return "nftables", "queues_unavailable"

    def _police(self, rates):
        if not rates and not self.policing:
            return
        chain = f"inet {self.table} saving"
        lines = [f"flush chain {chain}"]
        for direction, rate in rates.items():
            src, dst = self.paths[direction]
            burst = 2 * self.devices[direction][2]
            lines.append(
                f'add rule {chain} iifname "{src}" oifname "{dst}" '
                f"limit rate over {rate * 125} bytes/second burst {burst} bytes counter drop"
            )
        command(NFT, "-f", "-", data="\n".join(lines) + "\n")
        self.policing = bool(rates)
        if rates and not self._verified_rules(rates):
            raise ValueError("policer_readback")

    def _verified_rules(self, rates):
        data = json.loads(command(NFT, "-j", "list", "chain", "inet", self.table, "saving"))
        rules = [entry["rule"]["expr"] for entry in data["nftables"] if "rule" in entry]
        if len(rules) != len(rates):
            return False
        for expr, (direction, rate) in zip(rules, rates.items()):
            for i, key in enumerate(("iifname", "oifname")):
                if expr[i]["match"] != {
                    "op": "==",
                    "left": {"meta": {"key": key}},
                    "right": self.paths[direction][i],
                }:
                    return False
            limit = expr[2]["limit"]
            unit = {"bytes": 1, "kbytes": 1024, "mbytes": 1024**2}[limit["rate_unit"]]
            if not (
                limit["inv"]
                and limit["per"] == "second"
                and limit["rate"] * unit == rate * 125
                and "drop" in expr[-1]
            ):
                return False
        return True

    def _verified(self):
        rates = {}
        for direction, item in self.applied.items():
            kind, rate = item["algorithm"], item["rate"]
            if kind == "nftables":
                rates[direction] = rate
            else:
                root = self._queue(direction)
                if self.owned.get(direction) != kind or not matches_rate(root, kind, rate):
                    return False
        return not rates or self._verified_rules(rates)

    def _install(self, policy):
        applied, rates = {}, {}
        for direction in ("tx", "rx"):
            rate = policy.get(direction, 0)
            kind, reason = self._select(direction, rate)
            if kind:
                applied[direction] = {
                    "rate": rate,
                    "algorithm": kind,
                    "degraded": bool(reason),
                    "reason": reason,
                }
                if kind == "nftables":
                    rates[direction] = rate
        self._police(rates)
        self.applied = applied
        self.policy = policy

    def apply(self, policy):
        # A failure must never escape to serve(), which tears down the whole tunnel.
        if not isinstance(policy, dict) or any(
            type(policy.get(k, 0)) is not int or not 0 <= policy.get(k, 0) < 2**31 for k in ("tx", "rx")
        ):
            return {**self.applied, "error": "invalid_rate"}
        try:
            if policy == self.policy:
                with suppress(*ERRORS):
                    if self._verified():
                        return self.applied
            self._install(policy)
            return self.applied
        except ERRORS:
            try:
                self._install(self.policy or {})
            except ERRORS:
                self.clear()
                self.applied = {}
                self.policy = None
                with suppress(*ERRORS):
                    self._police({})
            return {**self.applied, "error": "shaping_failed"}
