"""One immutable radio snapshot for all consumers. No modem I/O in mock mode."""

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Protocol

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
class Snapshot:
    timestamp: float
    generation: int
    scene: str
    source: str = "mock"
    device: str = "mock-modem-01"
    sim: str = "ready"
    imei: str | None = field(default=None, repr=False)
    iccid: str | None = field(default=None, repr=False)
    retries: int | None = None
    registered: bool = False
    connected: bool = False
    reachable: bool = False
    operator: str | None = None
    bars: int | None = None
    rsrp: int | None = None
    rsrq: int | None = None
    sinr: int | None = None
    rssi: int | None = None
    rx: int = 0
    tx: int = 0
    ip: str | None = None


@dataclass(frozen=True)
class Result:
    action: str
    outcome: str
    generation: int


class ModemBackend(Protocol):
    def configure(self, settings: dict) -> None: ...
    def read(self) -> Snapshot: ...
    def subscribe(self, sink: Callable[[Snapshot], None]) -> Callable[[], None]: ...
    def command(self, action: str, value: str, request_id: str) -> Result: ...
    def result(self, request_id: str) -> Result | None: ...


class MockModem:
    def __init__(self, clock=time.time):
        self.clock = clock
        self._listeners = set()
        self._results = OrderedDict()
        self.last = None
        self.settings = {}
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
        return Snapshot(
            self.clock(),
            generation,
            scene,
            sim=sim,
            # Fixed lab fixtures for the U-LTE Pro adoption wizard, independent of device MAC.
            imei="000000000000018" if sim != "unknown" else None,
            iccid="89001010000000000018" if sim not in ("unknown", "absent") else None,
            retries={"pin": 3, "puk": 10}.get(scene),
            registered=registered,
            connected=connected,
            reachable=connected and scene != "unreachable",
            operator="Mock LTE" if registered else None,
            bars=bars,
            rsrp=(-120 + bars * 7) if bars else None,
            rsrq=(-19 + bars * 2) if bars else None,
            sinr=(-5 + bars * 5) if bars else None,
            rssi=(-105 + bars * 9) if bars else None,
            rx=usage * 819200,
            tx=usage * 229376,
            ip="192.0.2.10" if connected else None,
        )

    def configure(self, settings):
        self.settings = dict(settings)

    def read(self):
        state = self._state
        if state.connected:
            disabled = (
                self.settings.get("enabled") is False or self.settings.get("profile_enabled") is False
            )
            hard = self.settings.get("hard", 0)
            if disabled or 0 < hard <= state.rx + state.tx:
                return replace(
                    state,
                    scene="disconnected" if disabled else "quota",
                    ip=None,
                    connected=False,
                    reachable=False,
                )
        return state

    def subscribe(self, sink):
        self._listeners.add(sink)
        return lambda: self._listeners.discard(sink)

    def result(self, request_id):
        return self._results.get(request_id)

    def command(self, action, value, request_id):
        if request_id in self._results:
            return self.result(request_id)
        old = self.read()
        new = old
        outcome = "ok"
        if action == "scene" and value in SCENES:
            changed = (value in ONLINE) != old.connected or value in ("boot", "offline", "recovered")
            new = self._make(value, old.generation + int(changed))
        elif action == "wrong_pin" and old.scene == "pin":
            remaining = old.retries - 1
            new = (
                replace(old, retries=remaining, timestamp=self.clock())
                if remaining
                else self._make("puk", old.generation)
            )
            outcome = "rejected"
        elif action == "timeout":
            outcome = "timeout"
        elif action == "signal" and old.registered and value in ("0", "1", "2", "3", "4", "5"):
            n = int(value)
            new = replace(
                old,
                timestamp=self.clock(),
                bars=n,
                rsrp=-120 + n * 7,
                rsrq=-19 + n * 2,
                sinr=-5 + n * 5,
                rssi=-105 + n * 9,
            )
        elif action == "add_usage" and old.connected:
            new = replace(
                old, timestamp=self.clock(), rx=old.rx + 80 * 1024**2, tx=old.tx + 20 * 1024**2
            )
        else:
            raise ValueError("Invalid command for this scene")
        self._state = new
        self.last = self._results[request_id] = Result(action, outcome, new.generation)
        if len(self._results) > 256:
            self._results.popitem(last=False)
        for sink in tuple(self._listeners):
            sink(self.read())
        return self.last
