import asyncio
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ulte.controller import InformTarget

from .lab import LAN, agent
from .test_control import KEY, MGMT


class Targets(unittest.IsolatedAsyncioTestCase):
    def test_normalization_and_validation(self):
        for value, url in (
            ("192.168.88.4", "http://192.168.88.4:8080/inform"),
            ("controller.example:18080", "http://controller.example:18080/inform"),
            ("https://controller.example/inform", "https://controller.example:443/inform"),
            ("set-inform http://unifi:8080/inform/", "http://unifi:8080/inform"),
        ):
            self.assertEqual(InformTarget.parse(value, LAN).url(), url)
        for value in (
            "",
            "   ",
            [],
            True,
            "ftp://example.org/inform",
            "file:///etc/passwd",
            "http://private@example.org/inform",
            "http://example.org/login",
            "http://x:1/inform?key=y",
            "http://x/inform#z",
            "foo:-1",
            "a:0",
            "a:65536",
            "http://a:/",
            "https://--x/inform",
            "localhost",
            "127.0.0.1",
            "0.0.0.0",
            "169.254.169.254",
            "233.89.188.1",
            "255.255.255.255",
            "192.168.1.999",
            "controller.local\nheader",
            "set-inform http://controller:8080/inform;ls",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                InformTarget.parse(value, LAN)

    async def test_dns_records_filtering(self):
        target = InformTarget.parse("controller.example", LAN)
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", new_callable=AsyncMock) as fn:
            fn.return_value = [
                (0, 0, 0, "", (s, 8080)) for s in ("127.0.0.1", "192.168.88.4", "192.168.88.4")
            ]
            self.assertEqual(await target.resolve(LAN), ["192.168.88.4"])
            fn.return_value = [(0, 0, 0, "", ("169.254.0.1", 8080))]
            with self.assertRaises(ConnectionError):
                await target.resolve(LAN)
            fn.side_effect = socket.gaierror()
            with self.assertRaises(ConnectionError):
                await target.resolve(LAN)

    async def test_adopted_switch_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = agent(root)
            await a.handle(MGMT, LAN.gateway)
            await a.set_inform("192.168.88.4")
            self.assertEqual(a.state["authkey"], KEY)
            self.assertEqual(await a.targets(), [("192.168.88.4", "set-inform")])
            a = agent(root)
            self.assertEqual(await a.targets(), [("192.168.88.4", "set-inform")])
            await a.set_inform(None)
            self.assertEqual(await a.targets(), [(LAN.gateway, "已纳管")])
            self.assertTrue(a.adopted)
            await a.set_inform("192.168.88.4")
            await a.forget()
            self.assertIsNone(a.manual)
            self.assertNotIn("192.168.88.4", a.file.read_text())
