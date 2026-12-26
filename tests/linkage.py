"""Private LAN + controller + GRE. Default is Mock, real MM requires explicit opt-in."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from contextlib import AsyncExitStack
from dataclasses import asdict
from pathlib import Path

import aiohttp
from aiohttp import web

from ulte import inform
from ulte.cellular.backend import Sim7600
from ulte.modem import MockModem
from ulte.nethelper import DEV, IP, NFT, TABLE, Endpoint, command, read_lan

from .lab import TEST_PASSWORD, Lab
from .netns import isolated_pair
from .test_control import KEY, MGMT

CONTROLLER = "192.168.88.4"
PROFILE = {
    "_type": "setparam",
    "cfgversion": "lan-2",
    "system_cfg": (
        "lte.status=enabled\nlte.1.status=enabled\nlte.1.roaming=enabled\n"
        "lte.gre.tunnel.ip=100.96.0.0\nlte.gre.tunnel.netmask=255.255.255.254"
    ),
}
NOOP = {"_type": "noop", "interval": 30}


class TestNetwork:
    """Use the same GRE endpoint inside the user namespace without invoking sudo."""

    def __init__(self):
        self.endpoint = Endpoint("lab0")
        self.status = {"state": "waiting"}

    async def apply(self, tunnel):
        args = asdict(tunnel) if tunnel else None
        self.status = await asyncio.to_thread(self.endpoint.configure, args)
        return self.status


def discovery_query():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.sendto(bytes([2, 8, 0, 0]), ("10.12.34.2", 10001))
        response, addr = sock.recvfrom(2048)
        assert addr == ("10.12.34.2", 10001)
        assert response[:2] == bytes([2, 9]) and b"ULTEPEU" in response


async def exercise(remote, device, connect):
    async with AsyncExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        if device:
            modem = Sim7600(device, control=connect, usage_file=root / "meter.json")
            stack.push_async_callback(modem.close)
            radio = await modem.refresh()
            assert radio.registered and not radio.issue, radio.issue
            if connect and radio.bearer:
                raise RuntimeError("A data session already exists. Omit --connect to observe it.")
        else:
            modem = MockModem()
            modem.command("scene", "registered", "start")
        lab = await stack.enter_async_context(Lab(modem, read_lan("lab0")))
        a = lab.agent
        a.resolve = lambda lan: []
        a.network = TestNetwork()
        stack.callback(a.network.endpoint.clear)
        discovery = lab.console.discovery
        await discovery.open()
        stack.callback(discovery.transport.close)
        await asyncio.to_thread(
            remote, sys.executable, "-c", "from tests.linkage import discovery_query; discovery_query()"
        )
        assert discovery.received == discovery.sent == 1
        print("UDP discovery request and response OK")
        command(IP, "address", "add", CONTROLLER + "/32", "dev", "lo")
        received = []
        reply = MGMT

        async def handler(request):
            assert request.remote == a.lan.ip
            key = KEY if received else inform.DEFAULT_AUTHKEY
            packet = inform.decode(await request.read(), key)
            received.append(json.loads(packet.payload))
            return web.Response(body=inform.encode(json.dumps(reply).encode(), a.mac, key))

        server = web.Application()
        server.router.add_post("/inform", handler)
        runner = web.AppRunner(server, access_log=None)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        await web.TCPSite(runner, CONTROLLER, 8080).start()
        http = await stack.enter_async_context(
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(local_addr=(a.lan.ip, 0)),
                timeout=aiohttp.ClientTimeout(total=5),
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            )
        )

        async def exchange(message):
            nonlocal reply
            reply = message
            await a.inform_once(http)
            return received[-1]

        async def web_snapshot():
            async with http.get(lab.url + "/api/status") as response:
                assert response.status == 200
                return await response.json()

        async with http.post(
            lab.url + "/api/login", headers={"Origin": lab.url}, json={"password": TEST_PASSWORD}
        ) as response:
            assert response.status == 200
            token = (await response.json())["csrf"]
        endpoint = f"http://{CONTROLLER}:8080/inform"
        async with http.post(
            lab.url + "/api/set-inform",
            headers={"Origin": lab.url, "X-CSRF": token},
            json={"url": "set-inform " + endpoint},
        ) as response:
            assert response.status == 200 and (await response.json())["url"] == endpoint
        online = modem.read().connected
        first = await exchange(MGMT)
        assert first["inform_url"] == endpoint and a.method == "set-inform"
        print("Web set-inform across subnets OK")
        assert first["default"] and first["lte_connected"] == ("yes" if online else "no")
        if device:
            assert first.get("lte_iccid") and first.get("lte_imei")
        await exchange(PROFILE)
        ready = await exchange(NOOP)
        assert ready["cfgversion"] == "lan-2" and a.status == "connected"
        assert ready["system-stats"]["uptime"] == str(ready["uptime"])
        assert ready["lte_state"] == ("ready" if online else "connecting")
        assert ready["lte_radio"] == ("home" if online else "searching")
        if online:
            assert ready.get("lte_ip") and "lte_failover" not in ready
        assert type(ready["sys_stats"]["mem_buffer"]) is int
        counters = ready["if_table"][0]
        assert type(counters["rx_multicast"]) is int
        assert counters["tx_packets"] > 0 and counters["rx_packets"] > 0
        assert (await web_snapshot())["tunnel"]["state"] == "up"
        print("Adoption, setparam, readback, host stats and WebUI OK")
        remote(IP, "link", "add", "wan", "type", "gre", "local", "10.12.34.1", "remote", "10.12.34.2")
        remote(IP, "address", "add", "100.96.0.1/31", "dev", "wan")
        remote(IP, "link", "set", "dev", "wan", "up")
        await asyncio.to_thread(remote, "ping", "-n", "-c", "2", "-W", "1", "-i", "0.2", "100.96.0.0")
        stats = await a.network.apply(a._tunnel)
        assert stats["rx"] >= 2 and stats["tx"] >= 2
        await exchange({"_type": "cmd", "cmd": "set-locate"})
        assert (await web_snapshot())["oled"]["locating"]
        assert (await exchange({"_type": "unset-locate"}))["locating"]
        assert not (await web_snapshot())["controller"]["locating"]
        print("GRE round trip, Locate command, OLED and inform echo OK")

        if connect or not device:
            for up in (True, False):
                if device:
                    rid = modem.controls()["id"]
                    action = "connect" if up else "disconnect"
                    result = await modem.command(action, {}, rid)
                    assert result.outcome == "ok", result.outcome
                    assert await modem.command(action, {}, rid) == result
                else:
                    scene = "standby" if up else "disconnected"
                    modem.command("scene", scene, scene)
                snap = await web_snapshot()
                assert snap["modem"]["connected"] is up
                expected = "ready" if up else "connecting"
                hb = await exchange(NOOP)
                assert hb["lte_state"] == snap["lte_report"]["lte_state"] == expected
                assert "lte_failover" not in hb
                if up:
                    assert "lte_ip" in hb and "lte_rxbytes" in hb and "lte_txbytes" in hb
                assert len(a.reports.queue) == 1
                await a.report_once(http)
                notification = received[-1]
                assert not a.reports.queue and notification["inform_as_notif"]
                assert notification["lte_state"] == expected
                assert "sys_stats" not in notification
                assert notification.get("lte_iccid") and notification.get("lte_imei")
                event = "EVENT_CONNECTED" if up else "EVENT_DISCONNECTED"
                assert notification["notif_payload"]["event"] == event
                assert notification["notif_payload"]["state"] == "STATE_" + expected.upper()
                print(event, "+ counters + encrypted notification + ACK OK")
        await exchange({"_type": "setdefault"})
        assert (
            not a.manual
            and not a.adopted
            and not a.reports.queue
            and a.network.status["state"] == "waiting"
        )
        assert DEV not in command(IP, "link") and TABLE not in command(NFT, "list", "tables")
        print("Forget and GRE cleanup OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="Observe an explicitly selected SIM7600 on a private bus")
    parser.add_argument(
        "--connect", action="store_true", help="Open one real auto-APN home-only test session"
    )
    args = parser.parse_args()
    if args.connect and not args.device:
        parser.error("--connect needs --device")
    if args.device and not os.environ.get("DBUS_SYSTEM_BUS_ADDRESS", "").startswith(
        "unix:path=/tmp/ulte-lab."
    ):
        parser.error("This test requires the isolated lab D-Bus")
    with isolated_pair() as remote:
        asyncio.run(exercise(remote, args.device, args.connect))


if __name__ == "__main__":
    main()
