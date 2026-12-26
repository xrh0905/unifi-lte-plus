"""Run with unshare --user --map-root-user --net .venv/bin/python -m tests.netns"""

import asyncio
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from ulte import nethelper
from ulte.nethelper import DEV, IP, NFT, TABLE, Endpoint, command

from .lab import TEST_PASSWORD, Lab


def request_from_peer(host):
    def check(src, path, password=None):
        c = http.client.HTTPConnection(host, timeout=2, source_address=(src, 0))
        headers = {"X-Forwarded-For": "10.12.34.1"}
        if password:
            headers.update({"Origin": "http://" + host, "Content-Type": "application/json"})
            c.request("POST", path, json.dumps({"password": password}), headers)
        else:
            c.request("GET", path, headers=headers)
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    src = "192.168.50.25"
    statuses = [check(src, p) for p in ("/", "/oled", "/api/oled", "/api/status")]
    statuses.append(check(src, "/api/login", TEST_PASSWORD))
    statuses.append(check("203.0.113.51", "/api/oled"))
    print(json.dumps(statuses))


async def check_routed_http(remote):
    """Reach the console through the veth from subnets other than the server's /24."""
    for src in ("192.168.50.25", "203.0.113.51"):
        remote(IP, "address", "add", src + "/32", "dev", "lo")
    async with Lab(lan=nethelper.read_lan("lab0")) as lab:
        result = await asyncio.to_thread(
            remote,
            sys.executable,
            "-c",
            "import sys; from tests.netns import request_from_peer; request_from_peer(sys.argv[1])",
            lab.console.host,
        )
        assert json.loads(result) == [200, 200, 200, 401, 200, 403], result
        print("routed HTTP, guest OLED, protected status, login and source filtering OK")


def check_channel(cfg, ping):
    """Exercise the production helper process, including cleanup on unexpected parent EOF."""
    owner, child = socket.socketpair()
    script = str(Path(nethelper.__file__).resolve())
    with child:
        proc = subprocess.Popen(
            ["/usr/bin/python3", "-I", "-S", script, "lab0"], stdin=subprocess.DEVNULL, stdout=child
        )
    owner.settimeout(8)
    try:
        with owner, owner.makefile("rb") as reader:
            assert json.loads(reader.readline())["state"] == "waiting"

            def call(data):
                owner.sendall(json.dumps(data).encode() + b"\n")
                return json.loads(reader.readline())

            assert (
                call({"local": "10.12.34.2", "peer": "10.12.34.1", "prefix": 30})["error"]
                == "invalid_outer_peer"
            )
            assert (
                call({"local": "10.12.34.6", "peer": "10.12.34.5", "prefix": 30})["error"]
                == "route_conflict"
            )
            assert call(cfg)["state"] == "up"
            ping(cfg["local"])
            assert call(cfg)["tx"] >= 2
            assert call(None)["state"] == "waiting"
            assert call(cfg)["state"] == "up"
    finally:
        proc.wait(timeout=8)
    assert proc.returncode == 0
    assert TABLE not in command(NFT, "list", "tables") and DEV not in command(IP, "link")
    print("helper IPC, route conflict rejection and cleanup on EOF OK")


@contextmanager
def isolated_pair():
    """Two ephemeral namespaces, with no uplinks or real gateway."""
    if [x["ifname"] for x in json.loads(command(IP, "-j", "link")) if "UP" in x["flags"]] or any(
        x["ifname"] not in ("lo", "gre0", "gretap0", "erspan0", "tunl0", "ip6tnl0")
        for x in json.loads(command(IP, "-j", "link"))
    ):
        raise SystemExit("Run in a fresh network namespace")
    peer = subprocess.Popen(["unshare", "--net", "sleep", "120"])

    def remote(*args, **kwargs):
        return command("nsenter", "-t", str(peer.pid), "-n", *args, **kwargs)

    try:
        for _ in range(100):
            if os.readlink(f"/proc/{peer.pid}/ns/net") != os.readlink("/proc/self/ns/net"):
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("gateway netns missing")
        command(IP, "link", "add", "lab0", "type", "veth", "peer", "name", "gateway")
        command(IP, "link", "set", "gateway", "netns", str(peer.pid))
        for run, name, ip in ((command, "lab0", "10.12.34.2"), (remote, "gateway", "10.12.34.1")):
            run(IP, "link", "set", "lo", "up")
            run(IP, "addr", "add", ip + "/24", "dev", name)
            run(IP, "link", "set", name, "up")
        command(IP, "route", "add", "default", "via", "10.12.34.1")
        yield remote
    finally:
        peer.terminate()
        peer.wait()


def check_gre(remote):
    def ping(ip):
        return remote("ping", "-n", "-W", "1", "-c", "2", "-i", "0.2", ip)

    device = Endpoint("lab0")
    try:
        asyncio.run(check_routed_http(remote))
        Path("/proc/sys/net/ipv4/ip_forward").write_text("1")
        remote(IP, "link", "add", "wan", "type", "gre", "local", "10.12.34.1", "remote", "10.12.34.2")
        remote(IP, "link", "set", "wan", "up")
        remote(
            NFT,
            "-f",
            "-",
            data="""table ip observe {
chain in { type filter hook input priority 0; ip protocol gre counter; }
chain out { type filter hook output priority 0; ip protocol gre counter; }
}""",
        )
        for i, (a, b, mask) in enumerate(
            (("100.96.0.0", "100.96.0.1", 31), ("100.96.0.6", "100.96.0.5", 30))
        ):
            cfg = {"local": a, "peer": b, "prefix": mask}
            remote(IP, "address", "flush", "dev", "wan")
            remote(IP, "address", "add", b + "/" + str(mask), "dev", "wan")
            start = device.configure(cfg)
            assert start["state"] == "up" and start["mtu"] == 1476
            assert ", 0% packet loss" in ping(a)
            after = device.configure(cfg)
            print(f"round {i + 1}: {a}/{mask}, RX {after['rx']} TX {after['tx']}")
            assert after["rx"] >= 2 and after["tx"] >= 2
            if i == 1:
                assert "100.96.0.0" not in command(IP, "addr", "show", "dev", DEV)
        seen = json.loads(remote(NFT, "-j", "list", "table", "ip", "observe"))["nftables"]
        counters = [
            e["counter"]["packets"]
            for r in seen
            if "rule" in r
            for e in r["rule"]["expr"]
            if "counter" in e
        ]
        print("outer protocol 47 counters", counters)
        assert len(counters) == 2 and min(counters) >= 4
        remote(IP, "route", "add", "203.0.113.50/32", "dev", "wan")
        try:
            remote("ping", "-n", "-c", "1", "-W", "1", "203.0.113.50")
        except subprocess.CalledProcessError as exc:
            assert exc.returncode == 1
        else:
            raise AssertionError("unexpected reply")
        rules = command(NFT, "list", "chain", "inet", TABLE, "early")
        assert any("counter packets 1 " in line and "drop" in line for line in rules.splitlines()), (
            rules
        )
        print("forward enabled, off-endpoint packet dropped before routing")
        device.clear()
        assert TABLE not in command(NFT, "list", "tables") and DEV not in command(IP, "link")
        device = Endpoint("lab0")
        device.configure(cfg)
        ping(a)
        device.configure(None)
        assert TABLE not in command(NFT, "list", "tables") and DEV not in command(IP, "link")
        print("rebuild, restart and Forget clean")
        check_channel(cfg, ping)
    finally:
        device.clear()


def main():
    with isolated_pair() as remote:
        check_gre(remote)


if __name__ == "__main__":
    main()
