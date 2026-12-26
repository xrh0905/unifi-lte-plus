"""One immutable radio snapshot for all consumers. No modem I/O in mock mode."""

import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .firmware import Activity, cutoff
from .store import atomic

SCENES = {
    "boot": "开机",
    "offline": "模组离线",
    "no_sim": "未插卡",
    "pin": "等待 PIN",
    "puk": "等待 PUK",
    "searching": "搜索网络",
    "registered": "已注册",
    "connecting": "正在连接",
    "standby": "待命",
    "weak": "弱信号",
    "usage": "用量增加",
    "limited": "限速",
    "quota": "额度耗尽",
    "unreachable": "蜂窝不可达",
    "disconnected": "会话断开",
    "recovered": "恢复连接",
}
PLAYLIST = (
    "boot",
    "no_sim",
    "pin",
    "puk",
    "searching",
    "registered",
    "connecting",
    "standby",
    "weak",
    "usage",
    "limited",
    "quota",
    "disconnected",
    "recovered",
)
ONLINE = {"standby", "weak", "usage", "limited", "unreachable", "recovered"}
REGISTERED = ONLINE | {"registered", "connecting", "disconnected", "quota"}


@dataclass(frozen=True)
class PinCheck:
    """Confirmed result of one explicit verification, without the submitted code."""

    valid: bool
    remaining: int


@dataclass(frozen=True)
class Snapshot:
    """Backends publish on the event loop, advancing generation on rebind or SIM change.

    rx/tx are billing totals. usage_period identifies the accounting epoch, independent
    of bearer reconnects. Omit it if trustworthy usage totals are unavailable.
    """

    timestamp: float
    generation: int
    scene: str
    source: str
    device: str = field(repr=False)
    sim: str = "unknown"
    imei: str | None = field(default=None, repr=False)
    iccid: str | None = field(default=None, repr=False)
    usage_period: str | None = field(default=None, repr=False)
    mcc: str | None = None
    mnc: str | None = None
    spn: str | None = None
    rat: str | None = None
    band: str | None = None
    pdp_type: str | None = None
    sim_incompatible: bool | None = None
    pin_check: PinCheck | None = None
    retries: int | None = None
    pin_retries: int | None = None
    pin_lock: bool | None = None
    pin_verified: bool | None = None
    registered: bool = False
    connected: bool = False
    reachable: bool | None = None
    operator: str | None = None
    bars: int | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: int | None = None
    rssi: float | None = None
    saving: bool | None = None
    failover: bool = False
    rx: int = 0
    tx: int = 0
    session_rx: int | None = None
    session_tx: int | None = None
    session_start: int | None = None
    cycle_start: str | None = None
    ip: str | None = field(default=None, repr=False)
    # Hardware capabilities and independently observed layers of a real data session.
    model: str | None = None
    revision: str | None = None
    protocol: str | None = None
    plugin: str | None = None
    registration: str | None = None
    packet_attached: bool | None = None
    initial_bearer: bool | None = None
    enabled: bool | None = None
    quality: int | None = None
    snr: float | None = None
    bearer: bool | None = None
    managed: bool | None = None
    owned: bool = False
    apn: str | None = field(default=None, repr=False)
    auth_type: str | None = None
    allow_roaming: bool | None = None
    dns: tuple[str, ...] = field(default=(), repr=False)
    interface: str | None = None
    gateway: str | None = field(default=None, repr=False)
    prefix: int | None = None
    mtu: int | None = None
    sms_supported: bool | None = None
    voice_supported: bool | None = None
    issue: str | None = None

    def public(self, *, diagnostic=False):
        private = {"imei", "iccid", "device", "usage_period"}
        if diagnostic:
            private.update(("ip", "gateway", "interface", "dns", "apn", "spn"))
        return {k: v for k, v in asdict(self).items() if k not in private}


@dataclass(frozen=True)
class Result:
    action: str
    outcome: str
    generation: int


class ModemBackend(Protocol):
    """configure returns readback after application, or None if unconfirmed.

    This repeatable call only receives the sanitized profile. One-shot commands
    such as PIN verification are separate and must never run on config replay.
    """

    @property
    def last(self) -> Result | None: ...
    async def configure(self, settings: dict) -> Snapshot | None: ...
    def read(self) -> Snapshot: ...
    def subscribe(self, sink: Callable[[Snapshot], None]) -> Callable[[], None]: ...
    def command(self, action: str, value, request_id: str) -> Result | Awaitable[Result]: ...
    def result(self, request_id: str) -> Result | None: ...


class MockModem:
    def __init__(self, clock=time.time, *, period_file: Path | None = None):
        self.clock = clock
        self._listeners = set()
        self._results = OrderedDict()
        self.last = None
        self.settings = {}
        self.activity = Activity()
        self._period_file = period_file
        self._period = period_file.read_text() if period_file and period_file.exists() else "initial"
        self._state = self._make("standby", 1)

    def _make(self, scene, generation):
        sim = {
            "offline": "unknown",
            "boot": "unknown",
            "no_sim": "absent",
            "pin": "pin",
            "puk": "puk",
        }.get(scene, "ready")
        registered, connected = scene in REGISTERED, scene in ONLINE
        bars = (1 if scene == "weak" else 4) if registered else None
        usage = {"usage": 3840, "limited": 4608, "quota": 5120}.get(scene, 1280) if registered else 0
        now = self.clock()
        return Snapshot(
            now,
            generation,
            scene,
            source="mock",
            device="mock-modem-01",
            sim=sim,
            # Fixed lab fixtures for the U-LTE Pro adoption wizard, independent of device MAC.
            imei="000000000000018" if sim != "unknown" else None,
            iccid="89001010000000000018" if sim not in ("unknown", "absent") else None,
            usage_period=self._period if sim == "ready" else None,
            saving=scene == "limited" if sim == "ready" else None,
            cycle_start=datetime.fromtimestamp(now).strftime("%Y-%m-01") if sim == "ready" else None,
            mcc="001" if sim not in ("unknown", "absent") else None,
            mnc="01" if sim not in ("unknown", "absent") else None,
            spn="Mock LTE" if sim not in ("unknown", "absent") else None,
            rat="LTE" if registered else None,
            band="eutran-3" if registered else None,
            pdp_type="IPV4",
            sim_incompatible=False if sim not in ("unknown", "absent") else None,
            retries={"pin": 3, "puk": 10}.get(scene),
            pin_retries={"pin": 3, "puk": 0, "ready": 3}.get(sim),
            pin_lock={"pin": True, "puk": True, "ready": False}.get(sim),
            pin_verified={"pin": False, "puk": False, "ready": True}.get(sim),
            registered=registered,
            connected=connected,
            reachable=connected and scene != "unreachable",
            operator="Mock LTE" if registered else None,
            bars=bars,
            rsrp=(-130 + bars * 10) if bars else None,
            rsrq=(-21 + bars * 3) if bars else None,
            sinr=(-5 + bars * 5) if bars else None,
            rssi=(-105 + bars * 9) if bars else None,
            rx=usage * 819200,
            tx=usage * 229376,
            ip="192.0.2.10" if connected else None,
        )

    async def configure(self, settings):
        self.settings = dict(settings)
        return self.read()

    def read(self):
        state = self._state
        if state.connected:
            disabled = (
                self.settings.get("enabled") is False or self.settings.get("profile_enabled") is False
            )
            hard = cutoff(self.settings.get("hard", 0))
            if disabled or 0 < hard <= state.rx + state.tx:
                return replace(
                    state,
                    scene="disconnected" if disabled else "quota",
                    ip=None,
                    connected=False,
                    reachable=False,
                    saving=False,
                    failover=False,
                )
            monthly = self.settings.get("monthly_limit", 0)
            if 0 < monthly <= state.rx + state.tx or self.activity.saving:
                state = replace(state, saving=True)
            # Only the simulator has a synthetic, known tunnel-activity signal.
            if self.activity.active:
                state = replace(state, failover=True)
        if self.settings.get("apn") and state.sim == "ready":
            state = replace(state, apn=self.settings["apn"], allow_roaming=self.settings.get("roaming"))
        return state

    def tick(self):
        if not self.activity.history and not self.activity.saving:
            return
        old = self.read()
        self.activity.update(self.clock(), 0, 0, self.settings.get("activity_limit", 0))
        if old != self.read():
            self._state = replace(self._state, timestamp=self.clock())
            for sink in tuple(self._listeners):
                sink(self.read())

    def subscribe(self, sink):
        self._listeners.add(sink)
        return lambda: self._listeners.discard(sink)

    def result(self, request_id):
        return self._results.get(request_id)

    def command(self, action, value, request_id):
        if request_id in self._results:
            return self.result(request_id)
        old = self.read()
        new = self._state
        outcome = "ok"
        if action == "scene" and value in SCENES:
            changed = (value in ONLINE) != old.connected or value in ("boot", "offline", "recovered")
            new = self._make(value, old.generation + int(changed))
            self.activity = Activity()
        elif action == "wrong_pin" and old.scene == "pin":
            remaining = old.retries - 1
            new = (
                replace(old, retries=remaining, pin_retries=remaining, timestamp=self.clock())
                if remaining
                else self._make("puk", old.generation)
            )
            new = replace(new, pin_check=PinCheck(False, remaining))
            outcome = "rejected"
        elif action == "unlock" and old.scene == "pin" and not value:
            new = replace(
                self._make("searching", old.generation),
                pin_lock=True,
                pin_verified=True,
                pin_check=PinCheck(True, 3),
            )
        elif action == "timeout":
            outcome = "timeout"
        elif action == "signal" and old.registered and value in ("0", "1", "2", "3", "4", "5"):
            n = int(value)
            new = replace(
                new,
                timestamp=self.clock(),
                bars=n,
                rsrp=-130 + n * 10 if n else None,
                rsrq=-21 + n * 3 if n else None,
                sinr=-5 + n * 5,
                rssi=-105 + n * 9,
            )
        elif action == "add_usage" and old.connected:
            new = replace(
                self._state, timestamp=self.clock(), rx=old.rx + 80 * 1024**2, tx=old.tx + 20 * 1024**2
            )
        elif action == "advance" and old.connected and value.isdecimal() and len(value) <= 19:
            target = int(value)
            delta = target - old.rx - old.tx
            hard = self.settings.get("hard", 0)
            ceiling = hard if hard > 0 else self.settings.get("soft", 0)
            if delta <= 0 or target > ceiling:
                raise ValueError("Invalid usage target")
            new = replace(self._state, timestamp=self.clock(), rx=old.rx + delta)
        elif action == "reset_usage" and old.sim == "ready":
            period = secrets.token_hex(12)
            if self._period_file:
                atomic(self._period_file, period.encode())
            self._period = period
            self.activity = Activity()
            new = replace(self._make("standby", old.generation + 1), rx=0, tx=0)
        else:
            raise ValueError("Invalid command for this scene")
        if action in ("advance", "add_usage"):
            self.activity.update(
                new.timestamp, new.tx - old.tx, new.rx - old.rx, self.settings.get("activity_limit", 0)
            )
        self._state = new
        self.last = self._results[request_id] = Result(action, outcome, new.generation)
        if len(self._results) > 256:
            self._results.popitem(last=False)
        for sink in tuple(self._listeners):
            sink(self.read())
        return self.last
