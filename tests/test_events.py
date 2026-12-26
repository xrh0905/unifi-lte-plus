import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, create_autospec

import aiohttp
from aiohttp import web

from ulte import inform
from ulte.events import MAX_AGE, MAX_PENDING, display, limits
from ulte.modem import MockModem, ModemBackend, PinCheck, Snapshot
from ulte.payload import lte_fields

from .lab import LAN, MAC, TEST_PASSWORD, Lab, agent
from .test_control import KEY, MGMT

GIB = 1024**3
PROFILE = {
    "_type": "setparam",
    "cfgversion": "5",
    "system_cfg": "\n".join(
        [
            f"lte.datalimit.soft={4 * GIB}",
            f"lte.datalimit.hard={6 * GIB}",
            "lte.datalimit.threshold.1=50",
            "lte.datalimit.threshold.2=75",
            "lte.1.password=do-not-store",
        ]
    ),
}
NOOP = {"_type": "noop", "interval": 41}


class EventTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a = a = agent(self.root)
        for msg in [MGMT, PROFILE, NOOP]:
            await a.handle(msg, LAN.gateway)

    def test_steps(self):
        self.assertEqual(display(0), "0 B")
        self.assertEqual(display(1024), "1.0 KB")
        self.assertEqual(display(2047), "1.9 KB")
        self.assertEqual(display(1024 * 1000), "0.9 MB")
        self.assertEqual(display(1024**4), "1.0 TB")
        steps = limits({"soft": 101, "hard": 101, "thresholds": [75, 0, 100, -1, 50, 50, 999]})
        self.assertEqual([step.amount for step in steps], [50, 75, 101])
        self.assertEqual(steps[-1].event, "EVT_LTE_HardLimitCutoff")
        self.assertEqual(limits({"enabled": False, "soft": 1, "hard": 3}), [])
        self.assertEqual(limits({"hard": -1, "soft": -1}), [])

    async def test_crossings_and_recovery(self):
        a = self.a

        def advance(n, rid):
            a.modem.command("advance", str(n), rid)

        advance(2 * GIB - 1, "below")
        self.assertFalse(a.reports.queue)
        advance(2 * GIB, "on")
        advance(2 * GIB, "on")
        a.modem.command("add_usage", "", "more")
        await a.handle(PROFILE, LAN.gateway)
        self.assertEqual(len(a.reports.queue), 1)
        self.assertEqual(
            a.reports.queue[0]["payload"],
            {
                "event_string": "EVT_LTE_Threshold",
                "softlimit": "4.0 GB",
                "used": "2.0 GB",
            },
        )
        advance(4 * GIB + GIB // 2, "jump")
        self.assertEqual(
            a.reports.queue[-1]["payload"],
            {
                "event_string": "EVT_LTE_HardLimitUsed",
                "softlimit": "4.0 GB",
                "excess": "512.0 MB",
                "hard_data_left": "1.5 GB",
            },
        )
        self.assertEqual(len(a.reports.queue), 2)
        self.assertTrue(a.radio.connected)
        advance(6 * GIB, "cut")
        self.assertEqual(
            a.reports.queue[-1]["payload"],
            {
                "event_string": "EVT_LTE_HardLimitCutoff",
                "softlimit": "4.0 GB",
                "excess": "2.0 GB",
            },
        )
        self.assertFalse(a.radio.connected)
        self.assertEqual(lte_fields(a.radio)["lte_state"], "data_limit")
        self.assertEqual(a.reports.queue[-2]["payload"]["event"], "EVENT_DATA_LIMIT_REACHED")
        self.assertIsNone(a.public()["reports"]["next"])
        a.modem.command("reset_usage", "", "next-month")
        self.assertTrue(a.radio.connected)
        self.assertEqual(a.radio.rx + a.radio.tx, 0)
        self.assertEqual(a.reports.queue[-1]["payload"]["event"], "EVENT_DATA_LIMIT_CLEARED")
        advance(2 * GIB, "again")
        self.assertEqual(a.reports.queue[-1]["payload"]["event_string"], "EVT_LTE_Threshold")
        for private in ("do-not-store", a.radio.iccid, a.radio.imei, a.radio.usage_period):
            self.assertNotIn(private, a.file.read_text() + str(a.public()) + str(a.journal.entries))

    async def test_encrypted_delivery_and_restart(self):
        a = self.a
        seen = []

        async def handler(request):
            pkt = inform.decode(await request.read(), KEY)
            seen.append(json.loads(pkt.payload))
            if len(seen) == 1:
                return web.Response(status=503)
            if len(seen) == 2:
                return web.Response(body=b"not an acknowledgement")
            reply = {"_type": "noop", "interval": 99}
            return web.Response(body=inform.encode(json.dumps(reply).encode(), MAC, KEY))

        app = web.Application()
        app.router.add_post("/inform", handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, LAN.gateway, 8080).start()
        async with aiohttp.ClientSession() as client:
            a.modem.command("advance", str(2 * GIB), "cross")
            await a.report_once(client)
            self.assertEqual(a.reports.error, "HTTP 503")
            self.assertEqual(a.status, "connected")
            await a.report_once(client)
            self.assertEqual(len(seen), 1)
            a.reports.retry_at = 0
            await a.report_once(client)
            self.assertEqual(a.reports.error, "InformError")
            self.assertEqual(len(a.reports.queue), 1)
            a = agent(self.root)
            await a.configure()
            await a.report_once(client)
            self.assertEqual(len(seen), 2)
            await a.handle(NOOP, LAN.gateway)
            await a.report_once(client)
            self.assertEqual(a.interval, 41)
            self.assertEqual(a.count, 0)
            self.assertEqual(len(a.reports.queue), 0)
            self.assertEqual(a.public()["reports"]["acknowledged"], 1)
            for event in seen:
                self.assertTrue(event["inform_as_notif"])
                self.assertEqual(event["version"], a.firmware)
                self.assertEqual(event["notif_reason"], "event")
                self.assertEqual(event["notif_payload"]["used"], "2.0 GB")
                self.assertEqual(event["lte_state"], "ready")
                self.assertNotIn("sys_stats", event)
                self.assertNotIn("system-stats", event)
                self.assertNotIn("if_table", event)
                self.assertEqual(event["lte_iccid"], a.radio.iccid)
                self.assertEqual(event["lte_imei"], a.radio.imei)
                self.assertNotIn("do-not-store", str(event))
            a = agent(self.root)
            await a.configure()
            a.modem.command("advance", str(2 * GIB), "replayed")
            self.assertFalse(a.reports.queue)
            await a.inform_once(client)
            self.assertNotIn("inform_as_notif", seen[-1])
            self.assertEqual(int(seen[-1]["lte_rxbytes"]) + int(seen[-1]["lte_txbytes"]), 2 * GIB)
            self.assertEqual(a.count, 1)

    async def test_live_loop_coalesces_samples_and_retries_without_duplicate_heartbeat(self):
        a = self.a
        loop = asyncio.get_running_loop()
        started, rejected, accepted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        alerts, heartbeats = [], []

        async def handler(request):
            data = json.loads(inform.decode(await request.read(), KEY).payload)
            if data.get("inform_as_notif"):
                alerts.append(loop.time())
                if len(alerts) == 1:
                    rejected.set()
                    return web.Response(status=503)
                accepted.set()
            else:
                heartbeats.append(data)
                started.set()
            return web.Response(body=inform.encode(json.dumps(NOOP).encode(), MAC, KEY))

        app = web.Application()
        app.router.add_post("/inform", handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, LAN.gateway, 8080).start()
        task = asyncio.create_task(a.run())
        try:
            async with asyncio.timeout(8):
                await started.wait()
                a.modem.command("advance", str(2 * GIB), "threshold")
                await rejected.wait()
                for n in range(20):
                    a.modem.command("signal", str(n % 6), str(n))
                await accepted.wait()
                while a.reports.queue:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(alerts), 2)
        self.assertGreaterEqual(alerts[1] - alerts[0], 1.95)
        self.assertLessEqual(len(heartbeats), 3)
        self.assertEqual(heartbeats[-1]["lte_signal"], "Very weak signal strength (1)")
        self.assertEqual(a.public()["reports"]["acknowledged"], 1)
        self.assertEqual(a.interval, 41)

    async def test_warning_only_never_stops_a_session(self):
        a = self.a
        await a.handle(
            {**PROFILE, "system_cfg": f"lte.datalimit.soft={2 * GIB}\nlte.datalimit.hard=0"},
            LAN.gateway,
        )
        a.modem.command("advance", str(2 * GIB), "warning")
        self.assertEqual(a.reports.queue[0]["payload"]["event_string"], "EVT_LTE_HardLimitUsed")
        self.assertEqual(a.reports.queue[0]["payload"]["hard_data_left"], "0 B")
        self.assertTrue(a.radio.connected)
        self.assertIsNone(a.public()["reports"]["next"])

    async def test_offline_forget_and_expiration(self):
        a = self.a
        a.exchange = AsyncMock(side_effect=TimeoutError)
        a.modem.command("scene", "usage", "u")
        await a.report_once(None)
        self.assertEqual(a.reports.error, "TimeoutError")
        a.reports.clock = lambda: a.reports.queue[0]["time"] + MAX_AGE
        await a.report_once(None)
        self.assertFalse(a.reports.queue)
        self.assertEqual(a.public()["reports"]["dropped"], 1)
        a.reports.clock = lambda: 100
        a.modem.command("scene", "no_sim", "m")
        self.assertEqual(a.reports.queue[0]["payload"]["event"], "EVENT_SIM_REMOVED")
        await a.forget()
        a.modem.command("scene", "standby", "b")
        self.assertNotIn("EVENT_SIM_REMOVED", a.file.read_text())
        self.assertFalse(a.reports.queue)
        self.assertEqual(a.public()["reports"]["acknowledged"], 0)
        await a.report_once(None)
        a.exchange.assert_awaited_once()

    async def test_stale_sim_and_unknown_metrics(self):
        a = self.a
        old = a.radio
        new = Snapshot(
            timestamp=old.timestamp,
            scene="standby",
            generation=4,
            source="mm",
            device="private-usb-path",
            iccid="private-sim",
            sim="ready",
            registered=True,
            connected=True,
            usage_period="bill",
        )
        a.changed(new)
        for late in (old, replace(new, timestamp=new.timestamp - 5), replace(new, iccid="old-card")):
            a.changed(replace(late, rx=5 * GIB))
        self.assertEqual(a.radio, new)
        self.assertFalse(a.reports.queue)
        for key in (
            "lte_signal",
            "lte_sim_spn",
            "lte_sim_mcc",
            "lte_rsrp",
            "lte_band",
            "lte_rat",
            "lte_sim_incompatible",
        ):
            self.assertNotIn(key, lte_fields(new))
        a.changed(replace(new, rx=6 * GIB))
        self.assertFalse(a.reports.queue)
        a.changed(replace(new, scene="quota", connected=False, rx=6 * GIB))
        self.assertEqual(a.reports.queue[0]["payload"]["event"], "EVENT_DATA_LIMIT_REACHED")
        self.assertEqual(a.reports.queue[1]["payload"]["event_string"], "EVT_LTE_HardLimitCutoff")
        self.assertNotIn("private-", a.file.read_text() + str(a.public()) + str(a.journal.entries))
        self.assertNotIn("private-", repr(new))

    async def test_confirmed_pin_check_only(self):
        a = self.a
        a.modem.command("scene", "pin", "start")
        a.modem.command("timeout", "", "wait")
        a.changed(replace(a.radio, pin_check=PinCheck(True, 3)))
        self.assertNotIn("EVT_LTE_PinVerified", str(a.reports.queue))
        a.modem.command("wrong_pin", "", "fail")
        a.modem.command("wrong_pin", "", "fail")
        a.modem.command("unlock", "", "success")
        checks = [
            e["payload"]
            for e in a.reports.queue
            if e["payload"]["event_string"] == "EVT_LTE_PinVerified"
        ]
        self.assertEqual(
            checks,
            [
                {"event_string": "EVT_LTE_PinVerified", "valid": "0", "retries": "2"},
                {"event_string": "EVT_LTE_PinVerified", "valid": "1", "retries": "3"},
            ],
        )
        self.assertEqual(a.radio.sim, "ready")
        with self.assertRaises(ValueError):
            a.modem.command("unlock", "", "duplicate")
        a.modem.command("scene", "pin", "again")
        for i in range(3):
            a.modem.command("wrong_pin", "", f"try-{i}")
        self.assertEqual(a.radio.sim, "puk")
        self.assertEqual(a.reports.queue[-1]["payload"]["retries"], "0")
        self.assertEqual(lte_fields(a.radio)["sim_pin_tries_remaining"], 0)

    async def test_sim_change_and_incompatibility(self):
        a = self.a
        a.modem.command("advance", str(2 * GIB), "alert")
        a.modem.command("scene", "no_sim", "removed")
        a.modem.command("timeout", "", "again")
        self.assertEqual(len(a.reports.queue), 1)
        self.assertEqual(a.reports.queue[0]["payload"]["event"], "EVENT_SIM_REMOVED")
        a.modem.command("scene", "standby", "inserted")
        a.changed(replace(a.radio, sim_incompatible=True))
        a.changed(a.radio)
        self.assertEqual(
            a.reports.queue[-1]["payload"],
            {
                "event_string": "EVT_LTE_SimIncompatible",
                "mcc": "001",
                "mnc": "01",
            },
        )
        self.assertEqual(len(a.reports.queue), 3)
        a.changed(
            replace(a.radio, generation=a.radio.generation + 1, iccid="new", sim_incompatible=False)
        )
        self.assertFalse(a.reports.queue)
        a.changed(replace(a.radio, sim_incompatible=True, mnc="invalid"))
        self.assertFalse(a.reports.queue)

    async def test_reset_keeps_deduplication_period(self):
        path = self.root / "mock-period"
        modem = MockModem(period_file=path)
        period = modem.read().usage_period
        modem.command("reset_usage", "", "month")
        self.assertNotEqual(modem.read().usage_period, period)
        self.assertEqual(modem.read().usage_period, MockModem(period_file=path).read().usage_period)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    async def test_backend_readback_and_mock_isolation(self):
        backend = create_autospec(ModemBackend, instance=True)
        initial = Snapshot(
            10,
            2,
            "standby",
            "mm",
            "private-modem",
            sim="ready",
            iccid="private-card",
            connected=True,
            registered=True,
        )
        backend.read.return_value = initial
        backend.last = None
        backend.configure.return_value = initial
        lab = await self.enterAsyncContext(Lab(modem=backend))
        a = lab.agent
        await a.handle(MGMT, LAN.gateway)
        await a.handle(PROFILE, LAN.gateway)
        self.assertEqual(a.state["applied"], "5")
        self.assertNotIn("do-not-store", str(backend.configure.call_args))
        self.assertFalse(lab.console.snapshot()["mock"])
        self.assertFalse(lab.console.snapshot()["usage_known"])
        self.assertNotIn("lte_rxbytes", lte_fields(a.radio))
        self.assertNotIn("private-", str(lab.console.snapshot()))
        for value in (
            None,
            replace(initial, timestamp=4),
            replace(initial, generation=3, iccid="other"),
        ):
            backend.configure.return_value = value
            await a.handle({**PROFILE, "cfgversion": "6"}, LAN.gateway)
            self.assertEqual(a.state["config_error"], "modem_not_confirmed")
            self.assertEqual(a.state["applied"], "5")
            self.assertEqual(a.radio, initial)
        backend.configure.side_effect = TimeoutError
        await a.handle({**PROFILE, "cfgversion": "6"}, LAN.gateway)
        self.assertEqual(a.state["received"], "6")
        self.assertEqual(a.state["applied"], "5")
        backend.configure.side_effect = None
        backend.configure.return_value = initial
        await a.configure()
        self.assertEqual(a.state["applied"], "6")
        callback = backend.subscribe.call_args.args[0]
        callback(replace(initial, timestamp=11, usage_period="private-period"))
        callback(replace(initial, timestamp=12, usage_period="private-period", rx=2 * GIB))
        self.assertEqual(a.reports.queue[0]["payload"]["event_string"], "EVT_LTE_Threshold")
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
            headers = {"Origin": lab.url}
            async with client.post(
                lab.url + "/api/login", headers=headers, json={"password": TEST_PASSWORD}
            ) as r:
                headers["X-CSRF"] = (await r.json())["csrf"]
            async with client.post(
                lab.url + "/api/mock", headers=headers, json={"id": "x", "action": "unlock"}
            ) as r:
                self.assertEqual(r.status, 403)
        backend.command.assert_not_called()

    async def test_disabling_limits_cancels_usage_and_keeps_connection(self):
        a = self.a
        a.modem.command("advance", str(2 * GIB), "first")
        await a.handle(
            {
                **PROFILE,
                "cfgversion": "6",
                "system_cfg": "lte.datalimit.soft=0\nlte.datalimit.hard=0\nlte.datalimit.threshold.1=50",
            },
            LAN.gateway,
        )
        self.assertFalse(a.reports.queue)
        self.assertIsNone(a.public()["reports"]["next"])
        self.assertTrue(a.radio.connected)
        a.modem.command("add_usage", "", "again")
        self.assertFalse(a.reports.queue)

    async def test_queue_bound_and_policy_change(self):
        a = self.a
        a.modem.command("advance", str(2 * GIB), "hit")
        for i in range(MAX_PENDING + 2):
            a.modem.command("scene", "disconnected" if i % 2 == 0 else "standby", str(i))
        self.assertEqual(len(a.reports.queue), MAX_PENDING)
        self.assertEqual(a.reports.queue[0]["payload"]["event_string"], "EVT_LTE_Threshold")
        self.assertEqual(a.public()["reports"]["dropped"], 3)
        await a.handle({**PROFILE, "system_cfg": "lte.status=disabled"}, LAN.gateway)
        self.assertIsNone(a.public()["reports"]["next"])
        self.assertNotIn("EVT_LTE_Threshold", a.file.read_text())
