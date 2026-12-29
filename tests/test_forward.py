"""Coordinator tests with a fake helper, no elevated permissions."""

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ulte.forward import Forward, address, interface, rules
from ulte.modem import Snapshot
from ulte.nethelper import Tunnel
from ulte.network import Network

LINK = Tunnel.create("100.80.1.0", "31")
RADIO = Snapshot(
    100,
    7,
    "standby",
    "sim7600",
    "test",
    connected=True,
    owned=True,
    bearer=True,
    ip="192.0.2.2",
    gateway="192.0.2.1",
    interface="wwan9",
    dns=("203.0.113.53",),
)


class Forwarding(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.radio = RADIO
        self.modem = SimpleNamespace(read=lambda: self.radio, managed_data=True)
        self.net = Network("enp1s0", modem=self.modem)
        self.net.lan.request = AsyncMock(return_value={"state": "ready", "mtu": 1476})
        self.net.inner.request = AsyncMock(return_value={"state": "up", "wwan": "wwan9"})

    async def test_route_follows_owned_radio_rebind(self):
        self.assertEqual((await self.net.apply(LINK))["state"], "up")
        self.assertEqual(self.net.inner.request.call_args.args[0]["uplink"]["interface"], "wwan9")
        await self.net.apply(LINK)
        self.net.lan.request.assert_awaited_once()
        self.radio = replace(RADIO, generation=8, interface="wwan7", dns=())
        await self.net.apply(LINK)
        self.assertEqual(self.net.lan.request.await_count, 2)
        self.assertEqual(self.net.inner.request.call_args.args[0]["uplink"]["interface"], "wwan7")
        self.assertIsNone(self.net.inner.request.call_args.args[0]["uplink"]["dns"])
        self.assertEqual((await self.net.apply(None))["reason"], "configuration")
        self.net.inner.request.assert_awaited_with(None)

    async def test_no_routing_without_session_ownership(self):
        for change in (
            {"bearer": False},
            {"owned": False},
            {"connected": False},
            {"source": "mock"},
            {"ip": None},
        ):
            self.radio = replace(RADIO, **change)
            self.assertEqual((await self.net.apply(LINK))["reason"], "session")
            self.net.inner.request.assert_awaited_with(None)
        self.net.lan.request.assert_not_called()
        self.radio = replace(RADIO, interface="enp1s0")
        self.assertEqual((await self.net.apply(LINK))["error"], "wrong_wwan")
        self.radio = RADIO
        self.net.wwan = "wwan7"
        self.assertEqual((await self.net.apply(LINK))["error"], "wrong_wwan")
        self.assertIsNone(Network("enp1s0").inner)

    async def test_rebind_after_error(self):
        self.net.inner.request.return_value = {"state": "error", "error": "wwan_changed"}
        self.assertEqual((await self.net.apply(LINK))["state"], "error")
        self.net.inner.request.return_value = {"state": "up"}
        self.assertEqual((await self.net.apply(LINK))["state"], "up")
        self.assertEqual(self.net.lan.request.await_count, 2)

    async def test_rate_changes_do_not_rebuild_the_tunnel(self):
        for policy in ({}, {"tx": 128}, {"tx": 256, "rx": 512}, {}):
            await self.net.apply(LINK, shaping=policy)
            self.assertEqual(self.net.inner.request.call_args.args[0]["shaping"], policy)
        self.net.lan.request.assert_awaited_once()

    async def test_probe_drops_reply_after_rebind(self):
        self.assertIsNone(await self.net.check_connectivity())
        await self.net.apply(LINK)
        self.net.inner.request.return_value = {"reachable": True}
        self.assertTrue(await self.net.check_connectivity())

        async def change_session(msg):
            self.assertEqual(msg, {"check": True})
            self.radio = replace(RADIO, generation=8)
            return {"reachable": True}

        self.net.inner.request.side_effect = change_session
        self.assertIsNone(await self.net.check_connectivity())
        self.assertEqual(self.net.status["state"], "up")

    def test_input_validation(self):
        for name in ["lo", "ulte-gre", "wwan1'", "x\ny", "../../a", "-bad", "a" * 16]:
            with self.assertRaises(ValueError):
                interface(name)
        for value in ["0.0.0.0", "169.254.3.2", "127.0.0.1", "224.0.0.8", "example.org"]:
            with self.assertRaises(ValueError):
                address(value)
        with self.assertRaises(ValueError):
            Forward("wwan7", "bad")
        self.assertNotIn("dnat", rules(LINK, "wwan7", RADIO.ip, None, 1436))
        self.assertIn("dnat ip to", rules(LINK, "wwan7", RADIO.ip, "203.0.113.53", 1436))
