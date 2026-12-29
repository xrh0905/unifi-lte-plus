"""Exercise the kernel data path. Run in a new, empty user/network namespace."""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from ulte.forward import PREF, ROUTES, TABLE, Forward
from ulte.nethelper import DEV, IP, NFT, Endpoint, command
from ulte.shaping import TC

from .netns import isolated_pair

CFG = {"local": "100.80.1.0", "prefix": 31, "peer": "100.80.1.1"}
UPLINK = {"ip": "198.51.100.2", "gateway": "198.51.100.1", "dns": "203.0.113.50"}
TOKEN = "ulte-" + "a" * 24


@contextmanager
def namespace():
    peer = subprocess.Popen(["unshare", "--net", "sleep", "90"])
    try:
        for _ in range(150):
            if os.readlink(f"/proc/{peer.pid}/ns/net") != os.readlink("/proc/self/ns/net"):
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("namespace missing")
        yield peer.pid
    finally:
        peer.terminate()
        peer.wait()


@contextmanager
def enter(pid):
    if not pid:
        yield
        return
    with open("/proc/self/ns/net") as orig, open(f"/proc/{pid}/ns/net") as target:
        os.setns(target.fileno(), 0)
        try:
            yield
        finally:
            os.setns(orig.fileno(), 0)


def peer_gre(remote):
    remote(IP, "link", "add", "wan", "type", "gre", "local", "10.12.34.1", "remote", "10.12.34.2")
    remote(IP, "address", "add", CFG["peer"] + "/31", "dev", "wan")
    remote(IP, "link", "set", "dev", "wan", "up")
    remote(IP, "route", "add", UPLINK["dns"] + "/32", "dev", "wan")
    remote(
        NFT,
        "-f",
        "-",
        data="""table ip wire {
chain input { type filter hook input priority -5; iifname "gateway" ip daddr 203.0.113.50 counter; }
}""",
    )


def wan_link(isp):
    command(IP, "link", "set", "lo", "up")
    command(IP, "link", "add", "wan0", "type", "veth", "peer", "name", "cell")
    command(IP, "link", "set", "cell", "netns", str(isp))
    command(IP, "link", "set", "wan0", "mtu", "1420", "up")
    command(IP, "addr", "add", UPLINK["ip"] + "/30", "dev", "wan0")
    with enter(isp):
        command(IP, "link", "set", "lo", "up")
        command(IP, "link", "set", "cell", "mtu", "1420", "up")
        command(IP, "addr", "add", UPLINK["gateway"] + "/30", "dev", "cell")
        command(IP, "addr", "add", UPLINK["dns"] + "/32", "dev", "lo")


SERVER = """
import socket
from contextlib import closing
with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM)) as s:
    s.settimeout(4)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('203.0.113.50', port))
    if tcp:
        s.listen(1)
    print('ready', flush=True)
    if tcp:
        conn,addr=s.accept()
        with conn:
            assert conn.recv(512)==b'hello'
            conn.sendall(b'world'*4096)
    else:
        data,addr=s.recvfrom(512)
        assert data==b'hello'
        s.sendto(b'world',addr)
    print(addr[0])
"""
CLIENT = """
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as s:
    s.settimeout(3)
    s.connect((target,port))
    assert s.getsockname()[0]=='100.80.1.1'
    s.sendall(b'hello')
    if tcp:
        with s.makefile('rb') as reader:
            assert reader.read()==b'world'*4096
    else:
        assert s.recv(512)==b'world'
"""


def traffic(remote, isp, tcp, port):
    prefix = f"tcp={tcp};port={port}\n"
    server = subprocess.Popen(
        ["nsenter", "-t", str(isp), "-n", sys.executable, "-c", prefix + SERVER],
        stdout=subprocess.PIPE,
        text=True,
    )
    with server, server.stdout:
        assert server.stdout.readline().strip() == "ready"
        target = CFG["local"] if port == 53 else UPLINK["dns"]
        remote(sys.executable, "-c", prefix + f"target={target!r}\n" + CLIENT)
        assert server.stdout.readline().strip() == UPLINK["ip"]
        assert server.wait(timeout=3) == 0


def shaping(remote, gate, cfg, isp):
    def apply(tx=0, rx=0):
        result = gate.configure({**cfg, "shaping": {"tx": tx, "rx": rx}})
        assert result["state"] == "up" and "error" not in result["shaping"], result
        return result["shaping"]

    def queue(name):
        return next(
            q for q in json.loads(command(TC, "-j", "qdisc", "show", "dev", name)) if q.get("root")
        )

    initial = apply(128, 256)
    assert initial == apply(128, 256)
    for key, name in (("tx", "wan0"), ("rx", DEV)):
        kind = initial[key]["algorithm"]
        assert kind in ("cake", "tbf") and queue(name)["kind"] == kind
        assert initial[key]["degraded"] == (kind != "cake")
    # The 20 KiB response has to pass the downlink queue.
    started = time.monotonic()
    traffic(remote, isp, True, 4480)
    elapsed = time.monotonic() - started
    assert elapsed > 0.4, elapsed
    assert apply(0, 512)["rx"]["rate"] == 512
    assert queue("wan0")["handle"] == "0:"
    command(TC, "qdisc", "add", "dev", "wan0", "root", "handle", "abcd:", "fq_codel")
    mixed = apply(128, 512)
    assert mixed["tx"]["algorithm"] == "nftables" and mixed["tx"]["reason"] == "queue_in_use"
    assert mixed["rx"]["algorithm"] == initial["rx"]["algorithm"]
    # Feed a burst well above the token bucket capacity on the GRE to WAN path.
    remote(
        sys.executable,
        "-c",
        """
import socket
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    for _ in range(200):
        s.sendto(b'x'*1000, ('203.0.113.50', 4481))
""",
    )
    rules = json.loads(command(NFT, "-j", "list", "chain", "inet", TABLE, "saving"))["nftables"]
    assert any(
        e["counter"]["packets"] > 0
        for r in rules
        if "rule" in r
        for e in r["rule"]["expr"]
        if "counter" in e
    ), rules
    assert apply() == {}
    assert "limit rate" not in command(NFT, "list", "chain", "inet", TABLE, "saving")
    assert queue("wan0")["handle"] == "abcd:" and queue(DEV)["handle"] == "0:"
    command(TC, "qdisc", "del", "dev", "wan0", "root", "handle", "abcd:")
    with patch("ulte.shaping.TC", "/no/tc"):
        with patch("ulte.shaping.NFT", "/no/nft"):
            result = gate.configure({**cfg, "shaping": {"tx": 128, "rx": 1024}})
            assert result["state"] == "up" and result["shaping"]["error"] == "shaping_failed"
            traffic(remote, isp, False, 4482)
        limited = apply(128, 1024)
        assert all(limited[d]["reason"] == "tc_unavailable" for d in ("tx", "rx"))
        assert apply(128, 1024) == limited
    assert apply(256)["tx"]["algorithm"] == initial["tx"]["algorithm"]
    assert "limit rate" not in command(NFT, "list", "chain", "inet", TABLE, "saving")
    print("shaping, rate update, nft fallback and foreign queue OK", initial, round(elapsed, 2))


def test_forward(remote, pid, isp):
    cfg = {**CFG, "mtu": 1476, "uplink": UPLINK}
    endpoint = Endpoint("lab0", remote="10.12.34.1", transfer=(pid, TOKEN))
    before = command(IP, "-4", "route", "show", "default")
    with enter(pid):
        wan_link(isp)
        previous = command(IP, "-4", "rule")
        forwarding = Path("/proc/sys/net/ipv4/conf/wan0/forwarding")
        orig = forwarding.read_text()
        gate = Forward("wan0", TOKEN)
        command(IP, "rule", "add", "pref", str(PREF), "lookup", "main")
    assert endpoint.configure(CFG)["state"] == "ready"
    with enter(pid):
        try:
            gate.configure(cfg)
        except ValueError as exc:
            assert str(exc) == "policy_conflict"
        else:
            raise AssertionError("foreign rule replaced")
        finally:
            gate.clear()
        assert str(PREF) in command(IP, "rule")
        command(IP, "rule", "del", "pref", str(PREF), "lookup", "main")
    assert endpoint.configure(CFG)["state"] == "ready"
    with enter(pid):
        # A token belonging to another process must not delete this device.
        Forward("wan0", "ulte-" + "0" * 24).clear()
        try:
            result = gate.configure(cfg)
            assert result["state"] == "up" and result["mss"] == 1380
            assert forwarding.read_text().strip() == "1"
            assert Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "0"
            for address in (CFG["local"], UPLINK["dns"]):
                remote("ping", "-n", "-W", "1", "-c", "1", address)
            for port in (53, 4444):
                for tcp in (False, True):
                    traffic(remote, isp, tcp, port)
            result = gate.configure(cfg)
            assert min(result["rx"], result["tx"]) >= 6
            shaping(remote, gate, cfg, isp)
            print("GRE, SNAT, TCP/UDP, DNS, MSS OK", "split" if pid else "same", "namespace")
        finally:
            gate.clear()
        assert forwarding.read_text() == orig
        assert all(
            q["handle"] == "0:" for q in json.loads(command(TC, "-j", "qdisc", "show", "dev", "wan0"))
        )
        assert TABLE not in command(NFT, "list", "tables")
        assert command(IP, "-4", "rule") == previous
    assert endpoint.configure(CFG)["state"] == "ready"
    with enter(pid):
        try:
            assert gate.configure(cfg)["state"] == "up"
            command(IP, "link", "del", "dev", "wan0")
            try:
                remote("ping", "-n", "-W", "1", "-c", "1", UPLINK["dns"])
            except subprocess.CalledProcessError as exc:
                assert exc.returncode == 1
            else:
                raise AssertionError("forwarded after loss")
            assert "counter packets 0 " in remote(NFT, "list", "table", "ip", "wire")
            assert "unreachable default" in command(IP, "-4", "route", "show", "table", ROUTES)
        finally:
            gate.clear()
        assert DEV not in command(IP, "link")
        assert command(IP, "-4", "rule") == previous
        assert TABLE not in command(NFT, "list", "tables")
        assert not any(
            str(r.get("table")) == ROUTES
            for r in json.loads(command(IP, "-4", "-j", "route", "show", "table", "all"))
        )
    assert before == command(IP, "-4", "route", "show", "default")
    print("policy collision, token isolation, link loss, wired default and rollback OK")


def main():
    with isolated_pair() as remote:
        peer_gre(remote)
        with namespace() as isp:
            test_forward(remote, 0, isp)
        with namespace() as isp, namespace() as mobile:
            test_forward(remote, mobile, isp)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(exc.stderr, exc.stdout)
        raise
