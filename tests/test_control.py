import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web

from ulte import FIRMWARE, inform
from ulte.discovery import Discovery, option43, packet
from ulte.nethelper import Tunnel

from .lab import LAN, MAC, agent

KEY = "ab" * 16
MGMT = {"_type": "setparam", "mgmt_cfg": f"authkey={KEY}\nuse_aes_gcm=true\ncfgversion=1"}
CFG = {
    "_type": "setparam",
    "system_cfg": "lte.gre.tunnel.ip=100.96.1.0\nlte.gre.tunnel.netmask=255.255.255.254\nlte.simpin.pin=confidential\nlte.1.password=secret",
    "cfgversion": "2",
}


class Control(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.a = agent(self.path)

    async def test_controller_roundtrip(self):
        key = inform.DEFAULT_AUTHKEY
        seen = []
        replies = [
            None,
            MGMT,
            {"_type": "noop"},
            CFG,
            CFG,
            {"_type": "noop", "interval": 8},
            {"_type": "upgrade", "version": "7.1.33.16139", "url": "https://invalid.invalid/image"},
            {"_type": "set-locate"},
            {"_type": "cmd", "cmd": "unset-locate"},
            {"_type": "setdefault"},
        ]

        async def handler(request):
            nonlocal key
            self.assertEqual(request.remote, LAN.ip)
            pkt = inform.decode(await request.read(), key)
            self.assertEqual(pkt.mac, inform.mac_bytes(MAC))
            seen.append(json.loads(pkt.payload))
            reply = replies.pop(0)
            if not reply:
                return web.Response(status=404)
            data = inform.encode(json.dumps(reply).encode(), MAC, key, compress=False)
            key = KEY
            return web.Response(body=data)

        server = web.Application()
        server.router.add_post("/inform", handler)
        runner = web.AppRunner(server, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, LAN.gateway, 8080).start()
        a = self.a
        async with aiohttp.ClientSession() as client:
            for state in (
                "pending",
                "adopting",
                "adopting",
                "provisioning",
                "provisioning",
                "connected",
            ):
                await a.inform_once(client)
                self.assertEqual(a.status, state)
            self.assertEqual(a.interval, 10)
            self.assertEqual(seen[0]["model"], "ULTEPEU")
            self.assertEqual(seen[0]["version"], "7.0.110.16137")
            self.assertEqual(seen[0]["netmask"], "255.255.255.255")
            self.assertEqual(seen[0]["if_table"][0]["netmask"], str(LAN.network.netmask))
            self.assertNotIn("mbb", seen[0])
            self.assertTrue(seen[0]["default"])
            self.assertFalse(seen[2]["default"])
            self.assertEqual(seen[2]["cfgversion"], "?")
            self.assertEqual(seen[-1]["cfgversion"], "2")
            self.assertEqual(a.network.tunnel.peer, "100.96.1.1")
            self.assertNotIn("confidential", a.file.read_text())
            self.assertNotIn("secret", a.file.read_text())
            self.assertNotIn(KEY, json.dumps(a.public()))
            await a.inform_once(client)
            self.assertTrue(a.wake.is_set())
            self.assertEqual(a.firmware, "7.1.33.16139")
            a = agent(self.path)
            await a.configure()
            self.assertEqual(a.network.tunnel.local, "100.96.1.0")
            self.assertEqual(a.mac, MAC)
            await a.inform_once(client)
            self.assertTrue(a.locating)
            self.assertEqual(seen[-1]["version"], "7.1.33.16139")
            await a.inform_once(client)
            self.assertFalse(a.locating)
            self.assertTrue(seen[-1]["locating"])
            await a.inform_once(client)
            self.assertFalse(seen[-1]["locating"])
            self.assertFalse(a.adopted)
            self.assertIsNone(a.network.tunnel)
            self.assertNotIn(KEY, a.file.read_text())
            self.assertEqual(agent(self.path).firmware, "7.1.33.16139")

    async def test_locate_commands_and_duplicates(self):
        a = self.a
        await a.handle({"_type": "set-locate"}, LAN.gateway)
        self.assertFalse(a.locating)
        await a.handle(MGMT, LAN.gateway)
        await a.handle(CFG, LAN.gateway)
        for on, off in (
            ("set-locate", "unset-locate"),
            ("locate", "unlocate"),
            ("locate-on", "locate-off"),
        ):
            a.wake.clear()
            await a.handle({"_type": "cmd", "cmd": on}, LAN.gateway)
            self.assertTrue(a.wake.is_set())
            self.assertEqual(a.public()["last_locate"]["command"], on)
            started = a.locate_started
            await a.handle({"_type": on}, LAN.gateway)
            self.assertEqual(a.locate_started, started)
            await a.handle({"_type": "noop", "interval": 60}, LAN.gateway)
            self.assertEqual(a.interval, 3)
            await a.handle({"_type": off}, LAN.gateway)
            self.assertFalse(a.locating)
            await a.handle({"_type": "noop", "interval": 60}, LAN.gateway)
            self.assertEqual(a.interval, 60)
        await a.handle({"_type": "set-port-locate"}, LAN.gateway)
        self.assertFalse(a.locating)
        await a.handle({"_type": "set-locate"}, LAN.gateway)
        await a.forget()
        self.assertFalse(a.locating)
        self.assertIsNone(a.last_locate)

    async def test_invalid_config_and_recovery(self):
        a = self.a
        await a.handle(MGMT, LAN.gateway)
        await a.handle(CFG, LAN.gateway)
        await a.handle(
            {**CFG, "system_cfg": "lte.gre.tunnel.ip=1.2.3.4", "cfgversion": "3"}, LAN.gateway
        )
        self.assertEqual(a.status, "config_error")
        self.assertEqual(a.state["received"], "3")
        self.assertEqual(a.state["applied"], "2")
        self.assertIsNone(a.network.tunnel)
        await a.handle({**CFG, "cfgversion": "4"}, LAN.gateway)
        self.assertEqual(a.state["applied"], "4")
        await a.handle({"_type": "cmd", "cmd": "unknown_sensitive"}, LAN.gateway)
        self.assertNotIn("unknown_sensitive", str(a.journal.entries))

    async def test_same_builtin_version_does_not_record_an_upgrade(self):
        a = self.a
        await a.handle(MGMT, LAN.gateway)
        a.wake.clear()
        revision = a.journal.revision
        await a.handle({"_type": "upgrade", "version": FIRMWARE}, LAN.gateway)
        self.assertFalse(a.wake.is_set())
        self.assertEqual(a.journal.revision, revision)
        self.assertNotIn("firmware_version", agent(self.path).state)

    async def test_firmware_state_and_discovery(self):
        a = self.a
        msg = {"_type": "upgrade", "version": "7.0.123"}
        await a.handle(msg, LAN.gateway)
        self.assertEqual(a.firmware, FIRMWARE)
        await a.handle(MGMT, LAN.gateway)
        for version in ("7.0.123", "7.0.123.16912", "7.0.123-rc.1.16912", "7.0.111+18000.251212.1300"):
            await a.handle({**msg, "version": version}, LAN.gateway)
            self.assertEqual(a.firmware, version)
            self.assertIn(version.encode(), packet(2, 6, LAN, MAC, False, 2, 10, a.firmware))
            a.wake.clear()
            await a.handle({**msg, "version": version}, LAN.gateway)
            self.assertFalse(a.wake.is_set())
            for bad in (None, {}, 1, "bad", "7.0.1/../../", "7.0.1\n", "http://example.com"):
                await a.handle({**msg, "version": bad}, LAN.gateway)
                self.assertEqual(agent(self.path).firmware, version)

    async def test_discovery_socket(self):
        d = Discovery(self.a)
        await d.open()
        self.addCleanup(d.transport.close)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        # Mirrored WSL routes 127.0.0.1 via loopback0 unless both ends select lo.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, LAN.name.encode() + b"\0")
        sock.setblocking(False)
        loop = asyncio.get_running_loop()
        for q, r in ((b"\x01\0\0\0", b"\x01\0"), (b"\x02\x08\0\0", b"\x02\x09")):
            await loop.sock_sendto(sock, q, (LAN.ip, 10001))
            data = await asyncio.wait_for(loop.sock_recv(sock, 1500), 1)
            self.assertEqual(data[:2], r)
            self.assertEqual(len(data) - 4, int.from_bytes(data[2:4], "big"))
            fields = {}
            pos = 4
            while pos < len(data):
                size = int.from_bytes(data[pos + 1 : pos + 3], "big")
                fields[data[pos]] = data[pos + 3 : pos + 3 + size]
                pos += 3 + size
            self.assertEqual(pos, len(data))
            self.assertEqual(fields[12], b"ULTEPEU")
            self.assertEqual(fields[3], b"IL.qca956x.v" + FIRMWARE.encode())
            if data[0] == 2:
                self.assertEqual(fields[27], FIRMWARE.encode())
            await asyncio.sleep(0.21)
        self.assertEqual(d.received, 2)
        d.datagram_received(b"\x01\0\0\0", ("203.0.113.5", 10001))
        self.assertEqual(d.received, 2)

    async def test_typed_profile_and_redaction(self):
        a = self.a
        await a.handle(MGMT, LAN.gateway)
        config = (
            CFG["system_cfg"]
            + "\n"
            + """lte.1.apn=test.example
lte.1.username=test-private-user
lte.1.password=never=save
lte.1.auth=CHAP
lte.1.roaming=enabled
lte.1.externalantenna=disabled
lte.1.poepassthrough=disabled
lte.status=enabled
lte.1.status=enabled
lte.failovermode=failover
lte.datalimit.soft=1073741824
lte.datalimit.hard=2147483648
lte.datalimit.threshold.1=50
lte.datalimit.threshold.2=75"""
        )
        await a.handle({**CFG, "system_cfg": config}, LAN.gateway)
        settings = a.public()["settings"]
        self.assertTrue(settings["username_configured"] and settings["password_configured"])
        self.assertTrue(settings["roaming"])
        self.assertFalse(settings["external_antenna"] or settings["poe_passthrough"])
        self.assertEqual(settings["thresholds"], [50, 75])
        self.assertEqual(settings["auth"], "CHAP")
        self.assertEqual(settings["hard"], 2 * 1024**3)
        self.assertEqual(settings["apn"], "test.example")
        self.assertTrue(a.modem.read().connected)
        for secret in ("test-private-user", "never=save", "confidential"):
            self.assertNotIn(secret, a.file.read_text() + str(a.public()) + str(a.journal.entries))
        a = agent(self.path)
        await a.configure()
        a.modem.command("scene", "usage", "increment")
        self.assertEqual(a.modem.read().scene, "quota")
        self.assertFalse(a.modem.read().connected)
        await a.handle({"_type": "setdefault"}, LAN.gateway)
        self.assertIsNone(a.public()["settings"])
        self.assertTrue(a.modem.read().connected)

    async def test_policy_failure_and_disable(self):
        a = self.a
        await a.handle(MGMT, LAN.gateway)
        await a.handle(CFG, LAN.gateway)
        await a.handle(
            {**CFG, "cfgversion": "3", "system_cfg": "lte.datalimit.hard=bogus"}, LAN.gateway
        )
        self.assertEqual(a.state["config_error"], "invalid_lte_settings")
        self.assertEqual(a.state["applied"], "2")
        await a.handle(
            {**CFG, "cfgversion": "4", "system_cfg": CFG["system_cfg"] + "\nlte.status=disabled"},
            LAN.gateway,
        )
        self.assertFalse(a.modem.read().connected)
        self.assertIsNone(a.network.tunnel)
        self.assertEqual(a.state["applied"], "4")

    def test_dhcp(self):
        self.assertEqual(option43("vendor_encapsulated_options = 01:04:c0:a8:01:05"), "192.168.1.5")
        self.assertIsNone(option43("option_43 = 01:04:0a:00"))
        self.assertIsNone(option43("option_43 = malformed"))

    def test_gre_validation(self):
        for local, mask in [
            ("100.70.0.0", "30"),
            ("10.1.0.2", "24"),
            ("127.0.0.1", "31"),
            ("224.0.0.2", "31"),
            ("10.2.0.1", "255.255.255.1"),
            ("10.2.0.1", "32"),
        ]:
            with self.assertRaises(ValueError):
                Tunnel.create(local, mask)
        self.assertEqual(Tunnel.create("100.80.0.3", "31").peer, "100.80.0.2")
        self.assertEqual(Tunnel.create("100.80.0.2", "30").peer, "100.80.0.1")
