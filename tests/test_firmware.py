"""Compatibility checks against the original e612 scripts, tables and display commands."""

import hashlib
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from ulte.events import limits, usage_payload
from ulte.firmware import SIGNALS, TRANSITIONS, Activity, cutoff, lte_bars, state, transition
from ulte.modem import MockModem
from ulte.oled import FONTS, Panel, date_text, usage_text
from ulte.payload import lte_fields
from ulte.settings import parse_settings, profile_command

from .lab import LAN, agent
from .test_control import MGMT


class Radio(unittest.TestCase):
    def setUp(self):
        modem = MockModem()
        self.scenes = {}
        for scene in ("boot", "no_sim", "pin", "puk", "searching", "registered", "standby", "quota"):
            modem.command("scene", scene, scene)
            self.scenes[scene] = modem.read()

    def test_all_state_edges(self):
        start = {state(s): s for s in self.scenes.values()}
        observed = set()
        for source, events in TRANSITIONS.items():
            before = start[source]
            for event, dest in events.items():
                after = self.scenes["no_sim"] if event == "SIM_REMOVED" else start[dest]
                self.assertEqual(transition(before, after), (event, dest.upper()))
                observed.add((source, event))
        self.assertEqual(len(observed), 18)
        self.assertEqual(
            transition(self.scenes["quota"], self.scenes["standby"]),
            ("DATA_LIMIT_CLEARED", "SEARCHING"),
        )
        self.assertIsNone(transition(self.scenes["pin"], self.scenes["puk"]))
        self.assertIsNone(transition(self.scenes["standby"], self.scenes["boot"]))
        self.assertIsNone(transition(self.scenes["registered"], self.scenes["registered"]))

    def test_signal_mode_and_omissions(self):
        self.assertIsNone(lte_bars(None, None))
        for idx, (rsrp, rsrq) in enumerate(
            zip((-125, -115, -105, -95, -85), (-125, -16, -13, -10, -7), strict=True)
        ):
            self.assertEqual(lte_bars(rsrp, rsrq), idx)
            self.assertEqual(lte_bars(rsrp + 0.1, None), idx + 1)
            self.assertEqual(lte_bars(-155, rsrq + 0.1), idx + 1)
        for idx, label in enumerate(SIGNALS):
            s = replace(self.scenes["registered"], bars=idx, rat="HSPA+", sinr=4)
            p = lte_fields(s)
            self.assertEqual(p["lte_signal"], label)
            self.assertEqual({p[k] for k in ("lte_mode", "lte_radio_mode", "lte_rat")}, {"WCDMA"})
            self.assertEqual(p["lte_sim_mnc"], 1)
            self.assertEqual(p["lte_radio"], "searching")
            self.assertNotIn("lte_sinr", p)
        for scene, radio in (("quota", "suspended"), ("standby", "home"), ("searching", "searching")):
            sample = replace(self.scenes[scene], failover=True, saving=True)
            p = lte_fields(sample)
            self.assertEqual(p["lte_radio"], radio)
            self.assertIs(p.get("lte_failover"), True if sample.connected else None)
            self.assertEqual(p["lte_saving"], "1")
            for field in ("lte_txbytes", "lte_rxbytes", "lte_pdptype"):
                self.assertIsInstance(p[field], str)
        self.assertEqual(lte_fields(self.scenes["boot"]), {})
        self.assertEqual(lte_fields(self.scenes["puk"])["sim_pin_tries_remaining"], 0)

    def test_limits_and_settings(self):
        gib = 2**30
        self.assertEqual(cutoff(gib), gib)
        self.assertEqual(cutoff(gib + 1), gib + 1 - 100 * 1024**2)
        cfg = parse_settings(
            {
                "lte.datalimit.soft": "101",
                "lte.datalimit.hard": "125",
                "lte.datalimit.threshold.1": "50",
                "lte.datalimit.threshold.3": "99",
                "lte.datalimit.startday": "32",
                "lte.status": "AcTive",
                "lte.1.poepassthrough": "disabled",
                "lte.1.auth": "chap",
                "lte.datasaving.throttle.rx": "128",
                "lte.datasaving.limit.monthly": "800",
            }
        )
        self.assertIs(cfg["enabled"], True)
        self.assertIs(cfg["poe_passthrough"], False)
        self.assertEqual(cfg["auth"], "NONE")
        self.assertEqual(cfg["startday"], 1)
        self.assertEqual(cfg["monthly_limit"], 800)
        self.assertEqual(cfg["throttle_rx"], 128)
        self.assertEqual([s.amount for s in limits(cfg)], [50, 101, 113, 125])
        self.assertEqual(limits({"soft": 101}), [])
        soft = {"soft": 101, "hard": 0}
        (step,) = limits(soft)
        self.assertEqual(step.event, "EVT_LTE_HardLimitUsed")
        self.assertEqual(usage_payload(step, 101, soft)["hard_data_left"], "0 B")
        self.assertIn("unparsed", parse_settings({"lte.datalimit.threshold.1": "not-a-number"}))
        self.assertEqual(
            len(
                parse_settings({f"lte.datalimit.threshold.{i}": "5" for i in range(1, 12)})[
                    "thresholds"
                ]
            ),
            8,
        )

    def test_window_and_hysteresis(self):
        activity = Activity()
        self.assertFalse(activity.update(0, 0, 9000))
        self.assertFalse(activity.update(0, 4096))
        self.assertFalse(activity.update(1, 4095))
        self.assertTrue(activity.update(2, 1, 9, 10))
        self.assertTrue(activity.update(3, 0, 1, 10))
        self.assertFalse(activity.saving)
        self.assertTrue(activity.update(59.999, 0, 0, 10))
        self.assertTrue(activity.saving)
        self.assertFalse(activity.update(60, 0, 0, 10))
        self.assertEqual((activity.total, activity.tx, activity.rx), (4096, 0, 0))
        self.assertFalse(activity.update(62, 0, 0, 10))
        self.assertFalse(activity.saving)

    def test_profile_commands(self):
        self.assertFalse(profile_command({"lte-apn": "example"})["roaming"])
        self.assertTrue(profile_command({"lte-apn": "example", "lte-roaming-allowed": 1})["roaming"])
        with self.assertRaises(ValueError):
            profile_command({"lte-apn": "x", "lte-auth-type": "other"})


class Commands(unittest.IsolatedAsyncioTestCase):
    async def test_restart_before_the_first_successful_profile(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        a = agent(root)
        await a.handle(MGMT, LAN.gateway)
        await a.handle(
            {
                "_type": "setparam",
                "cfgversion": "pending",
                "system_cfg": "lte.1.status=enabled\nlte.gre.tunnel.ip=bad",
            },
            LAN.gateway,
        )
        self.assertTrue(a.lte_configured)
        self.assertNotIn("settings", a.state)
        recovered = agent(root)
        self.assertTrue(recovered.lte_configured)
        recovered.state["desired"] = {}
        await recovered.configure()
        self.assertTrue(recovered.lte_configured)
        self.assertEqual(recovered.state["applied"], "pending")
        await recovered.forget()
        self.assertFalse(agent(root).lte_configured)

    async def test_commands_and_first_config(self):
        a = agent(Path(self.enterContext(tempfile.TemporaryDirectory())))
        await a.handle(MGMT, LAN.gateway)
        first = a.first_config
        self.assertIsNotNone(first)
        await a.handle(MGMT, LAN.gateway)
        self.assertEqual(first, a.first_config)
        self.assertFalse(a.lte_configured)
        await a.handle(
            {"_type": "setparam", "system_cfg": "lte.1.status=enabled", "cfgversion": "2"}, LAN.gateway
        )
        self.assertTrue(a.lte_configured)
        await a.handle({"_type": "noop", "interval": 600}, LAN.gateway)
        self.assertEqual(a.interval, 300)
        await a.handle(
            {
                "_type": "cmd",
                "cmd": "lte-set-profile",
                "lte-apn": "test.example",
                "lte-username": "temp-data",
            },
            LAN.gateway,
        )
        self.assertEqual(a.radio.apn, "test.example")
        self.assertNotIn("temp-data", a.file.read_text())
        await a.handle({"_type": "cmd", "cmd": "lte-check-connectivity"}, LAN.gateway)
        self.assertEqual(a.reports.queue[-1]["payload"]["event"], "EVENT_CONNECTIVITY_DETECTED")
        self.assertEqual(a.reports.queue[-1]["payload"]["state"], "ready")
        before = a.radio
        await a.handle({"_type": "cmd", "cmd": "lte-reset-usage"}, LAN.gateway)
        self.assertEqual(a.last_lte_command["outcome"], "unverified")
        self.assertIs(before, a.radio)
        await a.forget()
        self.assertFalse(a.lte_configured)


class Display(unittest.TestCase):
    def setUp(self):
        self.s = replace(MockModem(lambda: datetime(2026, 12, 26, 12).timestamp()).read(), bars=5)
        self.panel = Panel(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.panel.fonts = [bytes(n * 8) for _, n, _ in FONTS]
        self.panel.screens = bytes(102400)

    def test_one_display_consistent_across_viewers(self):
        def show(t, **kwargs):
            return self.panel.render(self.s, now=t, **kwargs)[0]

        self.assertEqual(
            [show(t, configured=False) for t in (0, 4.9, 5, 9.99, 10, 15)], [0, 0, 27, 27, 28, 27]
        )
        self.assertEqual([show(t) for t in (20, 20, 20.999, 23.999, 24, 28)], [8, 8, 8, 8, 9, 9])
        self.assertEqual(show(29, locating=True), 0)
        self.assertEqual(show(39), 7)
        self.s = replace(self.s, scene="quota", connected=False)
        self.assertEqual([show(t) for t in (40, 43, 44)], [29, 29, 9])
        self.s = replace(self.s, scene="standby", connected=True, failover=True)
        self.assertEqual(show(45), 3)
        self.s = replace(self.s, scene="quota", connected=False)
        self.assertEqual(show(46), 9)
        self.s = replace(self.s, scene="offline", sim="unknown")
        self.assertEqual(show(47), 9)

    def test_animation_priority_and_date(self):
        self.assertEqual(date_text(self.s), "12/1-12/26")
        self.assertEqual(usage_text(0), "0 B")
        self.assertEqual(usage_text(1023), "1023 B")
        self.assertEqual(usage_text(1024), "1 KB")
        self.assertEqual(usage_text(5 * 1024**3 // 4), "1.25 GB")
        self.assertEqual(usage_text(999 * 1024), "0.98 MB")
        self.s = replace(self.s, cycle_start=None)
        render = self.panel.render
        self.assertEqual([render(self.s, now=t)[0] for t in (0, 3, 4, 8, 9)], [8, 8, 7, 7, 8])
        self.s = replace(self.s, registered=False, connected=False, scene="searching")
        self.assertEqual(
            [render(self.s, now=t)[0] for t in (15, 15.25, 15.5, 15.75, 16, 16.25)],
            [23, 23, 24, 25, 26, 23],
        )
        self.assertEqual(render(self.s, configured=False, lan_ready=False)[0], 15)
        self.assertEqual(render(self.s, first_config_age=0.75)[0], 44)
        self.assertEqual(render(replace(self.s, sim="pin"), configured=False)[0], 27)
        self.assertEqual(render(replace(self.s, sim="puk"), configured=False)[0], 37)
        self.assertEqual(render(replace(self.s, sim="absent"), locating=True)[0], 0)

    @unittest.skipUnless(Path(".local/oled/index.json").exists(), "local OLED import not present")
    def test_original_display_patterns(self):
        # SHA-256 of original ultedisplayd command strings interpreted independently
        # with the driver's portrait bitmap and three fonts. No images embedded.
        expected = {
            "insert": "2c7f39ba950a4e832e2f49eab86f14bc1048b126d10177b71dfa22cc00693912",
            "check": "0cf0f2566e819b398f52ab13e223962f743b4e92757fe1ade634909ced73f3e1",
            "puk": "1f97c38d2854be317fdf381cb59b09b706de87b18524c3bb1b1cde447a4c183f",
            "pin": "5990cbaad4e517ab86edc8d6e38d4ff5777ba7aec2259ed9f002d4560cc02963",
            "account": "4a68b7631f3db9b3e7a3f7be5a9234fb25bcfcaabf7941516aaae43882d4d67c",
            "saving-4": "a180af463ba6ea81fc451a4112e53b24ea43ebbcf311112129e9094e5f11c161",
            "saving-8": "cfc0c2c60153a9f827b2e4f641f80ca8007c7065cd49d4b98b197e6f6f2b4424",
            "lte-3": "06caa0d03c2ed5df62fddf27c366fefd87cb827deb52647438c1c00af7ce851d",
            "lte-4": "950e457c2d73822b1ebe17e29cdc3bb9fbe826a876f2b748a01ae62d2179e394",
            "lte-7": "e313af22dd6518e8611017a4662021e3bb80223a21acb048dd4ff4a561b076e8",
            "lte-8": "d0119c9602d15adc13f740c9cbf8dfccd3656725341f9ea54d962fed368d3d01",
            "12/1-12/26 1.25 GB": "174d4dabe763176d4864d63c2180bbda32504e52950e1fdaa05972f382e1cc28",
            "1/1-1/2 0 B": "b13050aaa404a281bc2e7016e147fea93dae7a296c46829a2fbd2b302a4062f6",
        }
        panel = Panel(Path(".local/oled"))

        def check(name, phase=0, **fields):
            _, frame = panel.render(replace(self.s, **fields), phase=phase)
            self.assertEqual(hashlib.sha256(frame).hexdigest(), expected.pop(name), name)

        for name, sim in (("insert", "absent"), ("pin", "pin"), ("puk", "puk")):
            check(name, sim=sim)
        check("check", sim_incompatible=True)
        check("account", scene="quota", connected=False)
        for flag in (False, True):
            page = 4 if flag else 8
            check("saving-" + str(page), saving=True, failover=flag)
            check("lte-" + str(page), failover=flag)
            check("lte-" + str(page - 1), phase=10, failover=flag)
        check("12/1-12/26 1.25 GB", phase=5, rx=5 * 2**28, tx=0)
        check(
            "1/1-1/2 0 B",
            phase=5,
            rx=0,
            tx=0,
            cycle_start="2026-01-01",
            timestamp=datetime(2026, 1, 2, 12).timestamp(),
        )
        self.assertFalse(expected)
