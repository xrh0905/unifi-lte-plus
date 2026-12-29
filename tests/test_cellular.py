"""Deterministic MM and NM object graphs. No system bus, serial device or actual PIN."""

import asyncio
import json
import secrets
import tempfile
import unittest
from datetime import date, datetime
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from dbus_fast import unpack_variants

from ulte.cellular.backend import Sim7600
from ulte.cellular.bus import DBUS, DEVICE, MM, MODEM, NM, SIGNAL, Unavailable
from ulte.cellular.connection import TABLE, Profile
from ulte.cellular.reader import Observation, Target, observe, session_fields
from ulte.cellular.usage import Meter, cycle
from ulte.modem import PinCheck, Snapshot
from ulte.payload import lte_fields

from .lab import LAN, TEST_PASSWORD, Lab
from .test_control import CFG, MGMT

MODEM_PATH = "/modem/0"
SIM = "/sim/0"
NET = "/devices/1"
BEARER = "/bearer/2"
ICCID = "synthetic-sim"
EQUIPMENT = "synthetic-equipment"
UID = "lab"
IP = "192.0.2.10"


class RadioBus:
    def __init__(self):
        self.changed = asyncio.Event()
        self.names = {MM: ":1.4", NM: ":1.8"}
        self.modem = {
            "Model": "SIMCOM_SIM7600CE-T",
            "Device": UID,
            "DeviceIdentifier": EQUIPMENT,
            "EquipmentIdentifier": "synthetic-imei",
            "Plugin": "simtech",
            "PrimaryPort": "cdc-wdm3",
            "Ports": [["cdc-wdm3", 6], ["wwan8", 2]],
            "Drivers": ["qmi_wwan"],
            "Sim": SIM,
            "State": 8,
            "UnlockRequired": 3,
            "UnlockRetries": {2: 3, 4: 10},
            "AccessTechnologies": 1 << 14,
            "SignalQuality": [20, False],
            "Bearers": [],
        }
        self.cell = {
            "RegistrationState": 1,
            "PacketServiceState": 2,
            "OperatorName": "Test",
            "EnabledFacilityLocks": 0,
        }
        self.signal = {"Rate": 0, "Lte": {"rsrp": -105.0, "rsrq": -10.0, "snr": 16.2, "rssi": -76.0}}
        self.objects = {
            MODEM_PATH: {
                MODEM: self.modem,
                MODEM + ".Modem3gpp": self.cell,
                SIGNAL: self.signal,
                MODEM + ".Messaging": {},
                MODEM + ".Voice": {},
            }
        }
        self.sim = {"Active": True, "OperatorIdentifier": "00101", "SimIdentifier": ICCID}
        self.device = {
            "DeviceType": 8,
            "Udi": MODEM_PATH,
            "Interface": "cdc-wdm3",
            "Managed": True,
            "IpInterface": "wwan8",
            "State": 30,
            "ActiveConnection": "/",
            "Ip4Config": "/ip",
        }
        self.bearer = {
            "BearerType": 1,
            "Interface": "wwan8",
            "Connected": True,
            "Ip4Config": {"method": 2, "address": IP, "dns1": "192.0.2.1", "mtu": 1450},
            "ReloadStatsSupported": True,
            "Stats": {"rx-bytes": 10, "tx-bytes": 7, "start-date": 1},
            "Properties": {"apn": "test.example", "allow-roaming": False},
        }
        self.pin_outcome = "ok"
        self.failure = None
        self.modem_id = EQUIPMENT
        self.bad_profile = False
        self.replaced = False
        self.calls = []
        self.closed = 0

    async def open(self):
        if self.failure:
            raise Unavailable(self.failure)

    async def close(self):
        self.closed += 1

    async def owner(self, name):
        return self.names[name]

    async def properties(self, owner, path, interface):
        return {
            (SIM, MM + ".Sim"): self.sim,
            (NET, DEVICE): self.device,
            (NET, DEVICE + ".Modem"): {"DeviceId": self.modem_id},
            (BEARER, MM + ".Bearer"): self.bearer,
            ("/ip", NM + ".IP4Config"): {"AddressData": [{"address": IP, "prefix": 30}]},
            (MODEM_PATH, SIGNAL): self.signal,
        }[(path, interface)]

    def set_connected(self, connected):
        self.modem.update(State=11 if connected else 8, Bearers=[BEARER] if connected else [])
        self.device.update(
            State=100 if connected else 30, ActiveConnection="/active/7" if connected else "/"
        )

    def lock(self):
        self.modem.update(State=2, UnlockRequired=2)
        self.cell["EnabledFacilityLocks"] = 1

    async def call(self, owner, path, interface, method, signature="", body=None):
        self.calls.append(method)
        if method == "GetManagedObjects":
            return [self.objects]
        if method == "GetDevices":
            return [[NET]]
        if interface == DBUS + ".Properties" and method == "Get":
            if self.replaced and body[1] == "SimIdentifier":
                return ["replacement"]
            values = self.modem if body[0] == MODEM else await self.properties(owner, path, body[0])
            return [values[body[1]]]
        if method == "SendPin":
            assert owner == self.names[MM] and path == SIM and signature == "s"
            if self.pin_outcome == "pin_rejected":
                retries = self.modem["UnlockRetries"]
                retries[2] -= 1
                if not retries[2]:
                    self.modem["UnlockRequired"] = 4
                raise Unavailable("pin_rejected")
            if self.pin_outcome == "timeout":
                raise TimeoutError
            self.modem.update(State=8, UnlockRequired=1)
            if self.pin_outcome == "swap":
                self.sim["SimIdentifier"] = "other-sim"
            return []
        if method == "AddAndActivateConnection2":
            assert signature == "a{sa{sv}}ooa{sv}"
            assert owner == self.names[NM] and body[1:3] == [NET, "/"]
            self.applied = unpack_variants(body[0])
            self.options = unpack_variants(body[3])
            self.set_connected(True)
            return ["/profiles/9", "/active/7", {}]
        if method == "GetAppliedConnection":
            if self.bad_profile:
                self.applied["ipv4"]["never-default"] = False
            return [self.applied, 1]
        if method == "DeactivateConnection":
            assert owner == self.names[NM] and body == ["/active/7"]
            self.set_connected(False)
            return []
        if method == "Setup":
            self.signal["Rate"] = body[0]
            return []
        raise AssertionError(method)


class Hardware(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bus = RadioBus()
        self.enterContext(
            patch("ulte.cellular.backend.observe", partial(observe, is_target=lambda m: True))
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.m = Sim7600(
            UID, bus=self.bus, control=True, usage_file=self.root / "usage.json", signal_interval=5
        )
        self.addAsyncCleanup(self.m.close)

    async def test_registration_is_not_a_bearer(self):
        radio = await self.m.refresh()
        self.assertEqual((radio.scene, radio.protocol, radio.sim), ("registered", "QMI", "ready"))
        self.assertTrue(radio.packet_attached and radio.registered)
        self.assertIsNone(radio.quality)
        self.assertEqual((radio.bars, radio.snr, radio.sinr), (3, 16.2, None))
        self.assertTrue(radio.sms_supported and radio.voice_supported)
        self.assertFalse(radio.connected or radio.bearer)
        self.assertEqual((radio.pin_lock, radio.pin_verified, radio.pin_retries), (False, True, 3))
        self.assertEqual(lte_fields(radio)["lte_radio"], "searching")
        self.assertNotIn("synthetic", json.dumps(radio.public()))
        self.assertEqual(self.m.controls()["actions"], ["connect"])
        self.assertNotIn("Setup", self.bus.calls)
        self.assertIsNotNone(await self.m.configure({"enabled": True, "profile_enabled": True}))
        for settings in (
            {"pin_requested": True},
            {"hard": 20},
            {"apn": "not.applied"},
            {"apn": "test.example", "roaming": True},
            {"enabled": False},
            {"username_configured": True},
        ):
            self.assertIsNone(await self.m.configure(settings))
        self.assertNotIn("SendPin", self.bus.calls)
        self.assertNotIn("AddAndActivateConnection2", self.bus.calls)

    async def test_adopted_pin_command_rejected_then_accepted(self):
        self.bus.pin_outcome = "pin_rejected"
        await self.m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=self.m))
        a = lab.agent
        code1, code2 = (str(secrets.randbelow(400000) + x) for x in (100000, 600000))
        message = {"_type": "cmd", "cmd": "lte-verify-pin", "lte-pin-code": code1}
        await a.handle(message, LAN.gateway)
        self.assertNotIn("SendPin", self.bus.calls)
        await a.handle(MGMT, LAN.gateway)
        await a.handle(
            {"_type": "setparam", "system_cfg": "lte.status=enabled", "cfgversion": "a"}, LAN.gateway
        )
        self.bus.lock()
        await self.m.refresh()
        await a.handle(message, LAN.gateway)
        self.assertEqual(a.last_lte_command["outcome"], "pin_rejected")
        self.assertEqual(lte_fields(a.radio)["lte_sim_pin_tries_left"], 2)
        self.assertEqual(a.reports.queue[-1]["payload"]["valid"], "0")
        await a.handle(message, LAN.gateway)
        self.assertEqual(a.last_lte_command["outcome"], "duplicate")
        self.assertEqual(self.bus.calls.count("SendPin"), 1)
        self.bus.pin_outcome = "ok"
        await a.handle({**message, "lte-pin-code": code2}, LAN.gateway)
        self.assertEqual(a.last_lte_command["outcome"], "ok")
        self.assertTrue(lte_fields(a.radio)["lte_is_sim_pin_verified"])
        self.assertEqual(self.bus.calls.count("SendPin"), 2)
        self.assertTrue(any(q["payload"].get("valid") == "1" for q in a.reports.queue))
        for code in (code1, code2):
            self.assertNotIn(code, a.file.read_text() + str(a.journal.entries))

    async def test_owned_cutoff_and_recovery_without_stopping_other_clients(self):
        m = Sim7600(
            UID, bus=self.bus, managed_data=True, control=True, usage_file=self.root / "meter.json"
        )
        self.addAsyncCleanup(m.close)
        self.bus.bearer["Stats"].update(
            {"start-date": int(datetime.now().timestamp()), "rx-bytes": 0, "tx-bytes": 0}
        )
        cfg = {"profile_enabled": True, "enabled": True, "soft": 101, "hard": 125, "thresholds": [50]}
        self.assertIsNone(await m.configure(cfg))
        await m._reconcile()
        self.assertTrue((await m.configure(cfg)).connected)
        self.bus.bearer["Stats"]["rx-bytes"] = 124
        self.assertTrue((await m.refresh()).connected)
        self.bus.bearer["Stats"]["tx-bytes"] = 1
        s = await m.refresh()
        self.assertEqual((s.scene, s.connected, s.rx + s.tx), ("quota", False, 125))
        self.assertEqual(lte_fields(s)["lte_radio"], "suspended")
        self.assertEqual(m.controls()["actions"], [])
        await m._reconcile()
        self.assertEqual((await m.configure(cfg)).scene, "quota")
        self.assertEqual(self.bus.calls.count("DeactivateConnection"), 1)
        self.assertIsNone(await m.configure({**cfg, "hard": 250}))
        await m._reconcile()
        self.assertTrue(m.read().connected)
        await m.configure({})
        self.bus.set_connected(True)
        self.assertIsNone(await m.configure(cfg))
        await m._reconcile()
        self.assertEqual(self.bus.calls.count("DeactivateConnection"), 2)
        self.assertTrue(m.read().connected and not m.read().owned)

    async def test_saving_thresholds_and_quota(self):
        m = Sim7600(UID, bus=self.bus, managed_data=True, usage_file=self.root / "saving.json")
        self.addAsyncCleanup(m.close)
        stats = self.bus.bearer["Stats"]
        stats.update({"start-date": int(datetime.now().timestamp()), "rx-bytes": 0, "tx-bytes": 0})
        cfg = {
            "profile_enabled": True,
            "activity_limit": 8192,
            "monthly_limit": 8200,
            "throttle_tx": 128,
            "throttle_rx": 512,
            "hard": 8300,
        }
        self.assertIsNone(await m.configure(cfg))
        await m._reconcile()
        self.assertIsNotNone(await m.configure(cfg))
        stats["tx-bytes"] = 8192
        await m.refresh()
        stats["rx-bytes"] = 1
        await m.refresh()
        self.assertEqual(m.shaping(), ({}, []))
        await m.refresh()
        self.assertEqual(m.shaping()[1], ["activity"])
        stats["rx-bytes"] = 8
        await m.refresh()
        self.assertEqual(m.shaping()[1], ["monthly", "activity"])
        self.assertFalse(m.read().saving)
        m.confirm_saving(True)
        stats["tx-bytes"] = 0
        self.assertTrue((await m.refresh()).saving)
        self.assertEqual(m.shaping()[1], ["monthly"])
        stats["rx-bytes"] = 108
        self.assertEqual((await m.refresh()).scene, "quota")
        self.assertEqual(m.shaping(), ({}, []))
        self.assertEqual(lte_fields(m.read())["lte_saving"], "0")

    async def test_controller_saving_readback_failure_recovery_and_removal(self):
        m = Sim7600(UID, bus=self.bus, managed_data=True, usage_file=self.root / "saving.json")
        self.addAsyncCleanup(m.close)
        self.bus.bearer["Stats"]["start-date"] = int(datetime.now().timestamp())
        await m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=m))
        a = lab.agent
        await a.handle(MGMT, LAN.gateway)
        cfg = CFG["system_cfg"].split("lte.simpin")[0] + "lte.1.status=enabled"
        await a.handle({**CFG, "system_cfg": cfg}, LAN.gateway)
        await m._reconcile()
        await a.configure()
        self.assertEqual(a.state["applied"], "2")
        failure = True

        async def apply(tunnel, *, shaping=None):
            readback = {}
            if shaping:
                self.assertEqual((shaping["tx"], shaping["rx"]), (128, 0))
                readback = (
                    {"error": "shaping_failed"}
                    if failure
                    else {
                        "tx": {
                            "algorithm": "tbf",
                            "rate": 128,
                            "degraded": True,
                            "reason": "cake_unavailable",
                        }
                    }
                )
            a.network.status = {"state": "up", "shaping": readback}
            return a.network.status

        a.network.apply = apply
        saving = cfg + "\nlte.datasaving.limit.monthly=17\nlte.datasaving.throttle.tx=128"
        await a.handle({**CFG, "cfgversion": "3", "system_cfg": saving}, LAN.gateway)
        self.assertEqual(a.state["config_error"], "shaping_failed")
        self.assertEqual(a.state["applied"], "2")
        self.assertEqual(lte_fields(a.radio)["lte_saving"], "0")
        failure = False
        await a._maintain_network()
        self.assertEqual(a.state["applied"], "3")
        self.assertEqual(a.payload.build(a, "test")["lte_saving"], "1")
        status = lab.console.snapshot()["tunnel"]["shaping"]
        self.assertEqual(status["triggers"], ["monthly"])
        self.assertTrue(status["tx"]["degraded"])
        revision = a.journal.revision
        await a._maintain_network()
        self.assertEqual(revision, a.journal.revision)
        failure = True
        await a._maintain_network()
        self.assertEqual(a.state["config_error"], "shaping_failed")
        self.assertEqual(a.network.status["shaping"]["tx"]["error"], "rate_unconfirmed")
        self.assertFalse(a.radio.saving)
        failure = False
        await a._maintain_network()
        self.assertNotIn("config_error", a.state)
        self.assertTrue(a.radio.saving)
        with patch("ulte.cellular.reader.time") as clock:
            clock.time.return_value = datetime.now().timestamp() + 32 * 86400
            await m.refresh()
            await a._maintain_network()
            self.assertFalse(a.radio.saving)
            self.assertFalse(a.network.status["shaping"])
            self.bus.bearer["Stats"]["tx-bytes"] += 17
            await m.refresh()
            await a._maintain_network()
            self.assertTrue(a.radio.saving)
        await a.handle({**CFG, "cfgversion": "4", "system_cfg": cfg}, LAN.gateway)
        self.assertEqual(lte_fields(a.radio)["lte_saving"], "0")
        self.assertEqual(self.bus.calls.count("AddAndActivateConnection2"), 1)

    async def test_wwan_activity_tracks_tx_and_expires(self):
        await self.m.refresh()
        await self.m.command("connect", {}, self.m.controls()["id"])
        stats = self.bus.bearer["Stats"]
        # Use explicit clock samples without changing asyncio's own monotonic clock.
        with patch("ulte.cellular.backend.time") as clock:
            clock.time.side_effect = lambda: datetime.now().timestamp()
            clock.monotonic.return_value = 5
            stats["rx-bytes"] += 9000
            self.assertFalse((await self.m.refresh()).failover)
            stats["tx-bytes"] += 8192
            self.assertTrue(lte_fields(await self.m.refresh())["lte_failover"])
            clock.monotonic.return_value = 50
            stats["tx-bytes"] += 4097
            self.assertTrue((await self.m.refresh()).failover)
            clock.monotonic.return_value = 65
            self.assertTrue((await self.m.refresh()).failover)
            clock.monotonic.return_value = 110
            self.assertNotIn("lte_failover", lte_fields(await self.m.refresh()))
            stats["tx-bytes"] += 10000
            self.assertTrue((await self.m.refresh()).failover)
            stats["tx-bytes"] = 1
            self.assertFalse((await self.m.refresh()).failover)
            await self.m.command("disconnect", {}, self.m.controls()["id"])
            self.bus.set_connected(True)
            await self.m.refresh()
            stats["tx-bytes"] += 20000
            self.assertFalse((await self.m.refresh()).failover)

    async def test_one_startup_check_per_confirmed_session(self):
        await self.m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=self.m))
        a = lab.agent
        await a.handle(MGMT, LAN.gateway)
        await a.handle(
            {"_type": "setparam", "system_cfg": "lte.1.status=enabled", "cfgversion": "2"}, LAN.gateway
        )
        a.network.check_connectivity = AsyncMock(side_effect=[True, False])
        for calls in (1, 2):
            await self.m.command("connect", {}, self.m.controls()["id"])
            a.network.status = {"state": "waiting", "mode": "forward"}
            await a.check_new_session()
            self.assertEqual(a.network.check_connectivity.await_count, calls - 1)
            a.network.status["state"] = "up"
            await a.check_new_session()
            await a.check_new_session()
            self.assertEqual(a.network.check_connectivity.await_count, calls)
            self.assertEqual(sum(q["label"] == "CONNECTIVITY_DETECTED" for q in a.reports.queue), 1)
            await self.m.command("disconnect", {}, self.m.controls()["id"])
        self.assertIsNone(a.last_lte_command)

    async def test_probe_reports_only_positive(self):
        self.bus.set_connected(True)
        await self.m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=self.m))
        a = lab.agent
        await a.handle(MGMT, LAN.gateway)
        await a.handle(
            {"_type": "setparam", "system_cfg": "lte.1.status=enabled", "cfgversion": "2"}, LAN.gateway
        )
        a.network.check_connectivity = AsyncMock(side_effect=[None, False, True])
        for outcome, count in [("unconfirmed", 0), ("unreachable", 0), ("ok", 1)]:
            await a.handle({"_type": "cmd", "cmd": "lte-check-connectivity"}, LAN.gateway)
            self.assertEqual(a.last_lte_command["outcome"], outcome)
            self.assertEqual(len(a.reports.queue), count)
        self.assertEqual(a.reports.queue[0]["payload"]["event"], "EVENT_CONNECTIVITY_DETECTED")
        self.assertEqual(a.reports.queue[0]["payload"]["state"], "ready")
        self.assertIsNone(a.radio.reachable)

    async def test_transient_controller_credentials_and_profile(self):
        m = Sim7600(UID, bus=self.bus, managed_data=True)
        self.addAsyncCleanup(m.close)
        await m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=m))
        a = lab.agent
        await a.handle(MGMT, LAN.gateway)
        self.bus.bearer["Properties"]["allowed-auth"] = 4
        defaults = {
            "_type": "setparam",
            "cfgversion": "2",
            "system_cfg": "lte.1.status=enabled\nlte.1.apn=test.example\nlte.1.roaming=disabled\n"
            "lte.1.auth=CHAP\nlte.1.username=test-account\nlte.1.password=test-secret",
        }
        await a.handle(defaults, LAN.gateway)
        self.assertEqual(a.state["config_error"], "modem_not_confirmed")
        await m._reconcile()
        await a.configure()
        self.assertEqual(a.state.get("applied"), "2")
        self.assertTrue(a.radio.owned and a.radio.connected)
        self.assertTrue(self.bus.applied["ppp"]["refuse-pap"])
        self.assertFalse(self.bus.applied["ppp"]["refuse-chap"])
        self.assertEqual(self.bus.applied["gsm"]["password-flags"], 2)
        self.assertEqual(self.bus.applied["gsm"]["username"], "test-account")
        self.assertEqual(a.radio.auth_type, "CHAP")
        self.assertTrue(a.public()["settings"]["password_configured"])
        self.bus.bearer["Properties"]["allowed-auth"] = 2
        request = {
            "_type": "cmd",
            "cmd": "lte-set-profile",
            "lte-apn": "test.example",
            "lte-auth-type": "PAP",
            "lte-username": "second-account",
            "lte-password": "second-secret",
        }
        await a.handle(request, LAN.gateway)
        self.assertEqual(a.last_lte_command["outcome"], "ok")
        self.assertEqual(a.radio.auth_type, "PAP")
        self.assertEqual(self.bus.applied["gsm"]["username"], "second-account")
        self.assertEqual(a.state["settings"]["auth"], "CHAP")
        await a.handle(request, LAN.gateway)
        self.assertEqual(self.bus.calls.count("AddAndActivateConnection2"), 2)
        self.bus.bearer["Properties"]["allowed-auth"] = 4
        await a.handle(defaults, LAN.gateway)
        await m._reconcile()
        await a.configure()
        self.assertEqual(a.radio.auth_type, "CHAP")
        status = a.file.read_text() + json.dumps(lab.console.snapshot()) + str(a.journal.entries)
        for secret in ("test-account", "test-secret", "second-account", "second-secret"):
            self.assertNotIn(secret, status)
        from .lab import agent

        restarted = Sim7600(UID, bus=self.bus, managed_data=True)
        self.addAsyncCleanup(restarted.close)
        new = agent(lab.root, restarted)
        self.addCleanup(new.unsubscribe)
        self.assertEqual(new.payload.build(new, "test")["cfgversion"], "?")
        await new.configure()
        self.assertIsNone(restarted._policy)
        self.assertEqual(self.bus.calls.count("AddAndActivateConnection2"), 3)

    async def test_auth_mismatch_never_applied(self):
        m = Sim7600(UID, bus=self.bus, managed_data=True)
        self.addAsyncCleanup(m.close)
        self.bus.bearer["Properties"]["allowed-auth"] = 2
        cfg = {"profile_enabled": True, "apn": "test.example", "auth": "PAP-CHAP", "roaming": False}
        self.assertIsNone(await m.configure(cfg))
        await m._reconcile()
        self.assertEqual(m.policy_error, "profile_mismatch")
        self.assertFalse(m.read().owned or m.read().connected)
        self.assertIsNone(await m.configure(cfg))
        self.assertEqual(self.bus.calls.count("DeactivateConnection"), 1)

    async def test_managed_profile_and_ignored_gpio(self):
        m = Sim7600(UID, bus=self.bus, control=True, managed_data=True)
        self.addAsyncCleanup(m.close)
        cfg = {
            "enabled": True,
            "profile_enabled": True,
            "external_antenna": True,
            "poe_passthrough": True,
            "apn": "test.example",
            "roaming": True,
        }
        self.bus.bearer["Properties"].pop("allow-roaming")
        self.assertIsNone(await m.configure(cfg))
        await m._reconcile()
        self.assertTrue(m.read().connected)
        self.assertFalse(self.bus.applied["gsm"]["home-only"])
        self.assertIsNotNone(await m.configure(cfg))
        await m._reconcile()
        self.assertEqual(self.bus.calls.count("AddAndActivateConnection2"), 1)
        self.assertNotIn("lte_ext_ant", lte_fields(m.read()))
        self.assertNotIn("lte_poe", lte_fields(m.read()))
        await m.command("disconnect", {}, m.controls()["id"])
        await m._reconcile()
        self.assertFalse(m.read().connected)
        self.assertIsNone(await m.configure(cfg))
        await m._reconcile()
        self.assertFalse(m.read().connected)
        await m.command("connect", {}, m.controls()["id"])
        self.assertIsNotNone(await m.configure(cfg))
        await m.configure({})
        self.assertFalse(m.read().connected)

    async def test_e612_auto_apn_with_roaming_does_not_request_a_profile_write(self):
        await self.m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=self.m))
        a = lab.agent
        await a.handle(MGMT, LAN.gateway)
        await a.handle(
            {
                "_type": "setparam",
                "cfgversion": "autoprofile",
                "system_cfg": "lte.status=enabled\nlte.1.status=enabled\nlte.1.roaming=enabled\n"
                "lte.1.externalantenna=disabled\nlte.1.poepassthrough=off\n"
                "lte.datalimit.hard=0\nlte.datalimit.soft=0\nlte.datalimit.threshold.1=50",
            },
            LAN.gateway,
        )
        await a.handle({"_type": "noop"}, LAN.gateway)
        self.assertEqual(a.status, "connected")
        self.assertEqual(a.state["applied"], "autoprofile")
        self.assertIsNone(a.radio.allow_roaming)
        self.assertFalse(a.radio.connected)
        self.assertNotIn("AddAndActivateConnection2", self.bus.calls)
        self.bus.set_connected(True)
        self.assertIsNone(await self.m.configure({"apn": "test.example", "roaming": True}))
        self.assertIsNotNone(await self.m.configure({"apn": "test.example", "roaming": False}))

    async def test_initial_eps_bearer_does_not_supply_ip_or_apn(self):
        self.bus.cell["InitialEpsBearer"] = BEARER
        self.bus.bearer["BearerType"] = 2
        self.bus.set_connected(True)
        radio = await self.m.refresh()
        self.assertTrue(radio.registered and radio.initial_bearer)
        self.assertFalse(radio.connected or radio.bearer)
        self.assertIsNone(radio.apn)
        self.assertIsNone(radio.ip)
        self.assertEqual(lte_fields(radio)["lte_state"], "connecting")
        self.assertNotIn("lte_apn", lte_fields(radio))
        self.bus.cell["InitialEpsBearer"] = "/"
        self.bus.bearer["BearerType"] = 1
        self.bus.bearer["Properties"]["allowed-auth"] = 6
        radio = await self.m.refresh()
        self.assertTrue(radio.connected and radio.bearer)
        self.assertFalse(radio.initial_bearer)
        self.assertEqual(lte_fields(radio)["lte_auth_type"], "PAP-CHAP")

    async def test_real_fields_in_controller_inform_even_before_adoption(self):
        await self.m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=self.m))
        a = lab.agent
        for manual in (False, True):
            if manual:
                await a.set_inform("192.168.88.4")
            url = a.manual.url() if manual else "http://test:8080/inform"
            for up in (False, True):
                self.bus.set_connected(up)
                await self.m.refresh()
                for notice in (None, {"event": "EVENT_CONNECTED"}):
                    data = a.payload.build(a, url, notice)
                    self.assertTrue(data["default"])
                    self.assertEqual(data["lte_imei"], "synthetic-imei")
                    self.assertEqual(data["lte_iccid"], ICCID)
                    self.assertEqual(data["lte_state"], "ready" if up else "connecting")
                    self.assertEqual(data.get("lte_ip"), IP if up else None)
                    self.assertEqual(data.get("lte_apn"), "test.example" if up else None)
                    self.assertIs(data["sim_pin_lock"], False)
                    self.assertIs(data["sim_pin_verified"], True)
                    self.assertNotIn("lte_sinr", data)
                    self.assertNotIn("lte_failover", data)
                    self.assertEqual("system-stats" in data, notice is None)
                preview = lab.console.snapshot()["lte_report"]
                for field in ("lte_imei", "lte_iccid", "lte_ip", "lte_apn"):
                    self.assertNotIn(field, preview)
        self.bus.modem["Sim"] = "/"
        self.bus.modem.update(State=-1, StateFailedReason=2)
        self.bus.modem["Bearers"] = []
        await self.m.refresh()
        empty = a.payload.build(a, url)
        self.assertIn("lte_imei", empty)
        self.assertNotIn("lte_iccid", empty)

    async def test_signal_setup_only_when_idle_and_restore(self):
        s = await self.m._refresh()
        await self.m._signals(s)
        await self.m._signals(s)
        self.assertEqual(self.bus.calls.count("Setup"), 1)
        self.assertEqual(self.bus.signal["Rate"], 5)
        await self.m.close()
        self.assertEqual(self.bus.signal["Rate"], 0)
        self.bus.signal["Rate"] = 17
        await self.m._signals(await self.m._refresh())
        await self.m.close()
        self.assertEqual(self.bus.signal["Rate"], 17)

    async def test_restart_loss_and_binding(self):
        first = await self.m.refresh()
        request = self.m.controls()["id"]
        self.bus.failure = "mm_missing"
        lost = await self.m.refresh()
        self.assertGreater(lost.generation, first.generation)
        self.assertEqual(lte_fields(lost), {})
        self.assertIsNone(lost.iccid)
        self.bus.failure = None
        self.bus.names[MM] = ":1.9"
        self.assertEqual((await self.m.refresh()).scene, "registered")
        with self.assertRaises(ValueError):
            await self.m.command("connect", {}, request)
        self.bus.modem["DeviceIdentifier"] = "different-radio"
        self.assertEqual((await self.m.refresh()).issue, "device_changed")
        self.assertEqual(self.m.controls()["actions"], [])
        self.assertNotIn("AddAndActivateConnection2", self.bus.calls)

    async def test_ambiguous_and_inactive(self):
        self.bus.objects["/modem/1"] = self.bus.objects[MODEM_PATH]
        self.assertEqual((await self.m.refresh()).issue, "ambiguous_device")
        del self.bus.objects["/modem/1"]
        self.bus.sim["Active"] = False
        self.assertEqual((await self.m.refresh()).issue, "sim_inactive")
        self.bus.sim["Active"] = True
        self.bus.replaced = True
        self.assertEqual((await self.m.refresh()).issue, "device_changed")
        self.bus.replaced = False
        self.bus.names[NM] = None
        state = await self.m.refresh()
        self.assertTrue(state.registered)
        self.assertEqual(state.issue, "nm_missing")
        self.assertEqual(self.m.controls()["actions"], [])

    async def test_mbim_and_ppp(self):
        self.bus.modem.update(Ports=[["cdc-wdm3", 7], ["wwan8", 2]], Drivers=["cdc_mbim"])
        self.bus.set_connected(True)
        s = await self.m.refresh()
        self.assertEqual(s.protocol, "MBIM")
        self.assertTrue(s.connected)
        self.assertFalse(s.owned)
        self.assertEqual(self.m.controls()["actions"], [])
        self.bus.bearer["Ip4Config"]["method"] = 1
        self.assertEqual((await self.m.refresh()).issue, "unsupported_protocol")
        self.bus.modem["Drivers"] = ["qmi_wwan"]
        self.assertEqual((await self.m.refresh()).issue, "unsupported_protocol")
        self.bus.modem["Model"] = "unrelated"
        self.assertEqual((await self.m.refresh()).issue, "unsupported_model")
        self.assertNotIn("DeactivateConnection", self.bus.calls)

    async def test_lock_and_single_use_after_rejection(self):
        self.bus.lock()
        self.bus.modem["UnlockRetries"][2] = 1
        before = await self.m.refresh()
        self.assertEqual(before.scene, "pin")
        self.assertEqual(self.m.controls()["actions"], ["unlock"])
        token = self.m.controls()["id"]
        with self.assertRaises(ValueError):
            await self.m.command("unlock", {"pin": "bad"}, token)
        self.assertNotIn("SendPin", self.bus.calls)
        self.bus.pin_outcome = "pin_rejected"
        value = {"pin": str(secrets.randbelow(9000) + 1000)}
        r1, r2 = await asyncio.gather(*(self.m.command("unlock", value, token) for _ in range(2)))
        self.assertEqual(r1, r2)
        self.assertEqual(r1.outcome, "pin_rejected")
        self.assertEqual(self.bus.calls.count("SendPin"), 1)
        s = self.m.read()
        self.assertEqual((s.sim, s.retries, s.pin_retries), ("puk", 10, 0))
        self.assertEqual(s.pin_check, PinCheck(False, 0))
        self.assertEqual(self.m.controls()["actions"], [])
        self.assertEqual(lte_fields(s)["sim_pin_tries_remaining"], 0)
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_success_timeout_swap_and_no_replay(self):
        for outcome, expected in (("ok", "ok"), ("timeout", "timeout"), ("swap", "unconfirmed")):
            self.bus.lock()
            self.bus.pin_outcome = outcome
            await self.m.refresh()
            token = self.m.controls()["id"]
            value = {"pin": str(secrets.randbelow(9000) + 1000)}
            before = self.bus.calls.count("SendPin")
            r = await self.m.command("unlock", value, token)
            self.assertEqual(r.outcome, expected)
            self.assertIs(r, await self.m.command("unlock", value, token))
            self.assertEqual(self.bus.calls.count("SendPin"), before + 1)
            self.assertEqual(self.m.read().pin_check, PinCheck(True, 3) if outcome == "ok" else None)
            reboot = Sim7600(UID, bus=self.bus, control=True)
            with self.assertRaises(ValueError):
                await reboot.command("unlock", value, token)
            await reboot.configure({"pin_requested": True})
            self.assertEqual(self.bus.calls.count("SendPin"), before + 1)

    async def test_no_binding_or_read_only_never_changes_modem(self):
        with self.assertRaises(ValueError):
            Sim7600(control=True)
        self.bus.lock()
        self.bus.sim["SimIdentifier"] = ""
        await self.m.refresh()
        self.assertFalse(self.m.controls()["actions"])
        backend = Sim7600(UID, bus=self.bus)
        await backend.refresh()
        self.assertIsNone(backend.controls()["id"])
        with self.assertRaises(ValueError):
            await backend.command("unlock", {}, "token")
        self.assertNotIn("SendPin", self.bus.calls)

    async def test_connect_readback_disconnect(self):
        await self.m.refresh()
        rid = self.m.controls()["id"]
        profile = {"apn": "test.example", "username": "test-user", "password": "synthetic-secret"}
        self.assertEqual((await self.m.command("connect", profile, rid)).outcome, "ok")
        self.assertEqual(self.m.controls()["actions"], ["disconnect"])
        self.assertTrue(self.m.read().owned and self.m.read().connected)
        self.assertIsNone(self.m.read().reachable)
        self.assertEqual(self.bus.options, {"persist": "volatile", "bind-activation": "dbus-client"})
        applied = self.bus.applied
        self.assertFalse(applied["connection"]["autoconnect"])
        self.assertEqual(applied["gsm"]["password-flags"], 2)
        self.assertEqual(applied["gsm"]["sim-id"], ICCID)
        self.assertEqual(applied["gsm"]["device-id"], EQUIPMENT)
        self.assertTrue(applied["gsm"]["home-only"])
        self.assertEqual(applied["ipv4"]["route-table"], TABLE)
        for field in ("ignore-auto-dns", "never-default", "ignore-auto-routes"):
            self.assertTrue(applied["ipv4"][field])
        self.assertEqual(applied["ipv6"]["method"], "disabled")
        self.assertEqual((await self.m.command("connect", profile, rid)).outcome, "ok")
        self.assertEqual(self.bus.calls.count("AddAndActivateConnection2"), 1)
        private = repr(self.m.read()) + repr(self.m.last) + str(self.m.read().public(diagnostic=True))
        for secret in (*profile.values(), EQUIPMENT, ICCID, IP):
            self.assertNotIn(secret, private)
        off = await self.m.command("disconnect", {}, self.m.controls()["id"])
        self.assertEqual(off.outcome, "ok")
        self.assertFalse(self.m.read().connected or self.m.read().owned)
        self.assertEqual(self.bus.calls.count("DeactivateConnection"), 1)

    async def test_profile_mismatch_never_publishes_connected(self):
        self.bus.bad_profile = True
        states = []
        self.m.subscribe(states.append)
        await self.m.refresh()
        r = await self.m.command("connect", {}, self.m.controls()["id"])
        self.assertEqual(r.outcome, "profile_mismatch")
        self.assertFalse(any(s.connected for s in states))
        self.assertIn("DeactivateConnection", self.bus.calls)
        self.assertGreater(self.bus.closed, 0)

    async def test_roaming_mismatch_and_device_change(self):
        self.bus.cell["RegistrationState"] = 5
        await self.m.refresh()
        r = await self.m.command("connect", {}, self.m.controls()["id"])
        self.assertEqual(r.outcome, "roaming_blocked")
        self.bus.modem_id = "other-device"
        r = await self.m.command("connect", {"roaming": True}, self.m.controls()["id"])
        self.assertEqual(r.outcome, "device_changed")
        self.assertNotIn("AddAndActivateConnection2", self.bus.calls)
        self.assertNotIn("DeactivateConnection", self.bus.calls)

    async def test_readback_rules(self):
        self.bus.set_connected(True)
        config = {"AddressData": [{"address": IP, "prefix": 30}]}

        def status():
            return session_fields(self.bus.modem, self.bus.device, self.bus.bearer, config)

        self.assertTrue(status()["connected"])
        self.bus.bearer["Ip4Config"]["address"] = "192.0.2.9"
        self.assertEqual(status()["issue"], "ipv4_unconfirmed")
        self.bus.bearer["Ip4Config"]["method"] = 3
        self.assertTrue(status()["connected"])
        self.bus.device["IpInterface"] = "other"
        self.assertEqual(status()["issue"], "session_unconfirmed")
        self.bus.device["IpInterface"] = "wwan8"
        self.bus.bearer["BearerType"] = 2
        self.assertFalse((await self.m.refresh()).connected)
        for args in (
            {"apn": "a..b"},
            {"apn": "a_#"},
            {"username": "no-apn"},
            {"roaming": 1},
            {"password": "no-user"},
            {"apn": "a", "username": "a\nb"},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Profile(**args)

    async def test_web_confirmed_local_only(self):
        await self.m.refresh()
        lab = await self.enterAsyncContext(Lab(modem=self.m))
        c = await self.enterAsyncContext(
            aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        )
        h = {"Origin": lab.url}
        async with c.post(lab.url + "/api/login", headers=h, json={"password": TEST_PASSWORD}) as resp:
            h["X-CSRF"] = (await resp.json())["csrf"]
        body = {"action": "connect", "id": self.m.controls()["id"], "value": {}}

        async def request():
            async with c.post(lab.url + "/api/modem", headers=h, json=body) as resp:
                return resp.status

        self.assertEqual(await request(), 403)
        await lab.agent.handle(MGMT, LAN.gateway)
        await lab.agent.handle(
            {"_type": "cmd", "cmd": "lte-verify-pin", "lte-pin-code": "malformed"}, LAN.gateway
        )
        self.assertFalse(any(m in self.bus.calls for m in ("SendPin", "AddAndActivateConnection2")))
        lab.agent.standalone = True
        self.assertEqual(await request(), 200)
        self.assertEqual(await request(), 200)
        self.assertEqual(self.bus.calls.count("AddAndActivateConnection2"), 1)
        body["id"] = "0" * 32
        self.assertEqual(await request(), 409)
        async with c.get(lab.url + "/api/diagnostics") as response:
            report = await response.text()
        for secret in (IP, ICCID, EQUIPMENT, "synthetic-imei", "test.example", self.m.controls()["id"]):
            self.assertNotIn(secret, report)


class Accounting(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "usage.json"
        self.meter = Meter(self.path)
        self.time = datetime(2026, 12, 26, 10, 15).timestamp()
        self.card = ICCID
        self.owner = ":1.4"

    def sample(self, rx=None, tx=None, *, start=0, connected=True):
        target = Target(self.owner, MODEM_PATH, UID, EQUIPMENT, SIM, self.card, ":1.8", NET)
        s = Snapshot(
            self.time,
            1,
            "standby" if connected else "registered",
            "sim7600",
            UID,
            sim="ready",
            iccid=self.card,
            connected=connected,
            bearer=connected,
        )
        stats = None if rx is None else (int(start or self.time - 100), rx, tx)
        return self.meter.apply(Observation(s, target, bearer=BEARER, stats=stats))

    def test_reconnect_reset_restart_and_swap(self):
        self.assertIsNone(self.sample().usage_period)
        self.assertIsNone(self.sample(connected=False).usage_period)
        zero = self.sample(0, 0)
        self.assertEqual((zero.rx, zero.tx, zero.cycle_start), (0, 0, "2026-12-01"))
        s = self.sample(9, 3)
        self.assertEqual((s.rx, s.tx, s.session_rx, s.session_tx), (9, 3, 9, 3))
        self.meter = Meter(self.path)
        self.assertEqual(self.sample(9, 3), s)
        s = self.sample(2, 5)
        self.assertEqual((s.rx, s.tx), (9, 5))
        s = self.sample(4, 6)
        self.assertEqual((s.rx, s.tx), (11, 6))
        resting = self.sample(connected=False)
        self.assertEqual((resting.rx, resting.tx), (11, 6))
        self.assertIsNone(resting.session_rx)
        self.assertIsNone(self.sample().usage_period)
        self.owner = ":1.7"
        s = self.sample(12, 8, start=self.time - 1)
        self.assertEqual((s.rx, s.tx), (23, 14))
        self.card = "other-synthetic-card"
        s = self.sample(6, 8)
        self.assertEqual((s.rx, s.tx), (6, 8))
        self.assertNotIn(ICCID, self.path.read_text())
        self.assertNotIn(self.card, self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_period_rollover_and_rollback(self):
        start = self.time - 1
        self.sample(100, 80, start=start)
        self.time = datetime(2027, 1, 1, 0, 1).timestamp()
        s = self.sample(110, 110, start=start)
        self.assertEqual((s.rx, s.tx, s.cycle_start), (10, 30, "2027-01-01"))
        self.card = "new"
        s = self.sample(70, 90, start=start)
        self.assertEqual((s.rx, s.tx), (0, 0))
        s = self.sample(75, 91, start=start)
        self.assertEqual((s.rx, s.tx), (5, 1))
        self.time = start
        self.assertIsNone(self.sample(107, 84, start=start).usage_period)
        self.assertEqual(cycle(datetime(2026, 2, 28).timestamp(), 31), date(2026, 1, 31))
        self.assertEqual(cycle(datetime(2026, 3, 3).timestamp(), 31), date(2026, 3, 3))
        self.assertEqual(cycle(datetime(2026, 1, 3).timestamp(), 8), date(2025, 12, 8))


class StaleControl(unittest.IsolatedAsyncioTestCase):
    async def test_sim_swap_invalidates_control_nonce(self):
        bus = RadioBus()
        self.enterContext(
            patch("ulte.cellular.backend.observe", partial(observe, is_target=lambda m: True))
        )
        m = Sim7600(UID, bus=bus, control=True)
        self.addAsyncCleanup(m.close)
        await m.refresh()
        old = m.controls()["id"]
        bus.sim["SimIdentifier"] = "different-card"
        with self.assertRaises(ValueError):
            await m.command("connect", {}, old)
        self.assertNotEqual(old, m.controls()["id"])
        self.assertNotIn("AddAndActivateConnection2", bus.calls)
