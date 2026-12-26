import base64
import json
import unittest

import aiohttp

from ulte import auth
from ulte.store import atomic
from ulte.web import lan_client

from .lab import LAN, MAC, TEST_PASSWORD, Lab
from .test_control import MGMT


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lab = await self.enterAsyncContext(Lab())
        self.client = await self.enterAsyncContext(
            aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        )
        self.url = self.lab.url
        self.headers = {"Origin": self.url}

    async def post(self, path, data):
        return await self.client.post(self.url + "/api/" + path, headers=self.headers, json=data)

    async def login(self):
        r = await self.post("login", {"password": TEST_PASSWORD})
        self.assertEqual(r.status, 200)
        cookie = r.headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "ulte_session="):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)
        self.headers["X-CSRF"] = (await r.json())["csrf"]

    async def test_auth_and_csrf(self):
        for endpoint in ("status", "events", "diagnostics"):
            async with self.client.get(self.url + "/api/" + endpoint) as r:
                self.assertEqual(r.status, 401)
        self.assertEqual((await self.client.get(self.url, headers={"Host": "abc.local"})).status, 200)
        self.headers["Origin"] = "http://unrelated.invalid"
        self.assertEqual((await self.post("login", {"password": TEST_PASSWORD})).status, 403)
        self.headers["Origin"] = self.url
        await self.login()
        self.assertEqual(
            (await self.client.get(self.url + "/api/status", headers={"Host": "abc.local"})).status, 403
        )
        body = {"action": "scene", "value": "pin", "id": "abc"}
        for invalid in ("", "bad"):
            async with self.client.post(
                self.url + "/api/mock", json=body, headers={"Origin": self.url, "X-CSRF": invalid}
            ) as r:
                self.assertEqual(r.status, 403)
        self.assertEqual((await self.post("mock", body)).status, 200)
        self.assertEqual((await self.post("mock", {"action": "wrong_pin", "id": "id1"})).status, 200)
        self.assertEqual((await self.post("mock", {"action": "wrong_pin", "id": "id1"})).status, 200)
        async with self.client.get(self.url + "/api/status") as r:
            self.assertEqual((await r.json())["modem"]["retries"], 2)
        self.assertEqual((await self.post("logout", {})).status, 200)
        self.assertEqual((await self.client.get(self.url + "/api/status")).status, 401)

    async def test_lockout(self):
        for _ in range(5):
            self.assertEqual((await self.post("login", {"password": "bad"})).status, 401)
        self.assertEqual((await self.post("login", {"password": TEST_PASSWORD})).status, 429)

    async def test_guest_display_and_routed_private_network(self):
        for address in ("192.168.50.25", "172.16.0.1", "10.8.7.6", LAN.ip):
            self.assertTrue(lan_client(address, LAN.network))
        for address in ("172.32.0.1", "203.0.113.50", "8.8.8.8", None):
            self.assertFalse(lan_client(address, LAN.network))
        for path in ("/", "/oled", "/app.js", "/style.css", "/api/oled"):
            async with self.client.get(self.url + path) as r:
                self.assertEqual(r.status, 200)
                self.assertNotIn("Set-Cookie", r.headers)
                self.assertEqual(r.headers["Cache-Control"], "no-store")
                if path == "/api/oled":
                    frame = await r.json()
                    self.assertLessEqual(
                        set(frame), {"id", "locating", "installed", "width", "height", "data"}
                    )
                    if frame["installed"]:
                        self.assertEqual(len(base64.b64decode(frame["data"])), 1024)
        self.assertEqual((await self.post("mock", {"id": "start", "action": "play"})).status, 401)
        self.assertFalse(self.lab.console.playing)

    async def test_locate_reflection_and_guest_access(self):
        a = self.lab.agent
        await a.handle(MGMT, LAN.gateway)
        self.assertEqual((await self.post("locate", {"enabled": True})).status, 401)
        await self.login()
        self.assertEqual((await self.post("locate", {"enabled": "false"})).status, 400)
        self.assertEqual((await self.post("locate", {"enabled": True})).status, 200)
        self.assertTrue(a.locating)
        self.assertEqual((await self.post("locate", {"enabled": True})).status, 200)
        self.assertTrue(a.locating)
        await a.handle({"_type": "unset-locate"}, LAN.gateway)
        self.assertFalse(a.locating)
        await self.post("logout", {})
        await a.handle({"_type": "cmd", "cmd": "set-locate"}, LAN.gateway)
        async with self.client.get(self.url + "/api/oled") as r:
            self.assertTrue((await r.json())["locating"])
        await a.handle({"_type": "cmd", "cmd": "unset-locate"}, LAN.gateway)
        async with self.client.get(self.url + "/api/oled") as r:
            self.assertFalse((await r.json())["locating"])

    async def test_set_inform_is_local_admin_only_and_persistent(self):
        a = self.lab.agent
        body = {"url": "set-inform http://controller.example:8080/inform"}
        self.assertEqual((await self.post("set-inform", body)).status, 401)
        await self.login()
        headers = {"Origin": self.url}
        self.assertEqual(
            (await self.client.post(self.url + "/api/set-inform", headers=headers, json=body)).status,
            403,
        )
        for invalid in ({}, {"url": "http://localhost/"}, {"url": "foo", "extra": 1}):
            self.assertEqual((await self.post("set-inform", invalid)).status, 400)
        a.wake.clear()
        self.assertEqual((await self.post("set-inform", body)).status, 200)
        self.assertTrue(a.wake.is_set() and a.force_inform)
        self.assertIn("controller.example", a.file.read_text())
        self.assertEqual(a.public()["inform_url"], "http://controller.example:8080/inform")
        async with self.client.get(self.url + "/api/diagnostics") as r:
            self.assertNotIn("controller.example", await r.text())
        self.assertEqual((await self.post("set-inform", {"url": None})).status, 200)
        self.assertIsNone(a.manual)
        self.assertNotIn("controller.example", a.file.read_text())
        a.standalone = True
        self.assertEqual((await self.post("set-inform", body)).status, 403)

    async def test_advancing_usage_requires_the_current_step(self):
        await self.login()
        a = self.lab.agent
        body = {"action": "advance", "value": str(2 * 1024**3), "id": "step1"}
        self.assertEqual((await self.post("mock", body)).status, 409)
        await a.handle(MGMT, LAN.gateway)
        await a.handle(
            {
                "_type": "setparam",
                "cfgversion": "2",
                "system_cfg": "lte.datalimit.soft=4294967296\nlte.datalimit.hard=8589934592\nlte.datalimit.threshold.1=50",
            },
            LAN.gateway,
        )
        self.assertEqual((await self.post("mock", {**body, "value": "8589934592"})).status, 409)
        self.assertEqual((await self.post("mock", body)).status, 200)
        self.assertEqual((await self.post("mock", body)).status, 200)
        self.assertEqual((await self.post("mock", {**body, "id": "stale"})).status, 409)
        self.assertEqual(len(a.reports.queue), 1)
        async with self.client.get(self.url + "/api/diagnostics") as r:
            data = await r.json()
            self.assertEqual(data["controller"]["reports"]["pending"], 1)
            for key in ("scope", "binding", "usage_period", "payload", "iccid", "imei", "device_path"):
                self.assertNotIn(key, json.dumps(data))

    async def test_diagnostics(self):
        await self.login()
        a = self.lab.agent
        a.state.update(authkey="private-secret", controller="10.1.1.1")
        a.state["settings"] = {"apn": "confidential.apn", "auth": "CHAP"}
        a.address = "10.1.1.1"
        a.network.status.update(outer_peer="10.1.1.1", peer="100.64.0.1")
        async with self.client.get(self.url + "/api/diagnostics") as r:
            report = await r.json()
            for value in (
                "private-secret",
                "confidential.apn",
                MAC,
                "10.1.1.1",
                "100.64.0.1",
                "192.0.2.10",
                "csrf",
                "password",
            ):
                self.assertNotIn(value, json.dumps(report))
            self.assertNotIn("data", report["oled"])
            self.assertNotIn("imei", report["modem"])
            self.assertNotIn("iccid", report["modem"])
        async with self.client.get(self.url + "/api/oled") as r:
            frame = await r.json()
            if frame["installed"]:
                self.assertEqual(len(base64.b64decode(frame["data"])), 1024)
        atomic(self.lab.root / "admin.hash", auth.hash_password("changed", 1000).encode())
        self.assertEqual((await self.client.get(self.url + "/api/status")).status, 401)
