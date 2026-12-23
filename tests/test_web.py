import base64
import json
import unittest

import aiohttp

from ulte import auth
from ulte.store import atomic

from .lab import MAC, TEST_PASSWORD, Lab


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lab = await self.enterAsyncContext(Lab())
        self.client = await self.enterAsyncContext(
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=False), cookie_jar=aiohttp.CookieJar(unsafe=True)
            )
        )
        self.url = self.lab.url
        self.headers = {"Origin": self.url}

    async def post(self, path, data):
        return await self.client.post(self.url + "/api/" + path, headers=self.headers, json=data)

    async def login(self):
        r = await self.post("login", {"password": TEST_PASSWORD})
        self.assertEqual(r.status, 200)
        cookie = r.headers["Set-Cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=Strict", "__Host-"):
            self.assertIn(flag, cookie)
        self.headers["X-CSRF"] = (await r.json())["csrf"]

    async def test_auth_and_csrf(self):
        for endpoint in ("status", "events", "diagnostics", "oled"):
            async with self.client.get(self.url + "/api/" + endpoint) as r:
                self.assertEqual(r.status, 401)
        self.assertEqual((await self.client.get(self.url, headers={"Host": "abc.local"})).status, 403)
        self.headers["Origin"] = "https://unrelated.invalid"
        self.assertEqual((await self.post("login", {"password": TEST_PASSWORD})).status, 403)
        self.headers["Origin"] = self.url
        await self.login()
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
