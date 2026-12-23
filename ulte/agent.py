"""UniFi inform state machine, adapted from uhg/agent.py for ULTEPEU and asyncio."""

import asyncio
import hashlib
import json
import re
import time
import zlib

import aiohttp

from . import FIRMWARE, discovery, inform
from .nethelper import Tunnel
from .payload import Payload
from .settings import parse_settings
from .store import save

GRE_KEYS = ("lte.gre.tunnel.ip", "lte.gre.tunnel.netmask", "lte.gre.tunnel.peer")
MAX_REPLY = 2 * 1024**2


def parse_kv(text: str) -> dict[str, str]:
    """Parse UniFi key=value config text (mgmt_cfg / system_cfg)."""
    if not isinstance(text, str):
        raise TypeError("expected text configuration")
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def safe_version(value):
    if isinstance(value, (str, int)) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", str(value)):
        return str(value)
    raise ValueError("invalid configuration version")


class Agent:
    def __init__(self, lan, modem, network, journal, directory, resolve=discovery.candidates):
        self.lan, self.modem, self.network, self.journal = lan, modem, network, journal
        self.resolve = resolve
        self.file = directory / "adoption.json"
        self.state = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.mac = self.state.setdefault("mac", lan.mac)
        save(self.file, self.state)
        self.boot = time.monotonic()
        self.locating = False
        self.status = "discovering"
        self.http = None
        self.address = None
        self.method = None
        self.last_inform = None
        self.interval = 3
        self.failures = 0
        self.payload = Payload()
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.last_error = ""
        self.count = 0
        self._resolved = []
        self._expires = 0
        self._tunnel = None

    @property
    def firmware(self):
        return self.state.get("firmware_version", FIRMWARE)

    @property
    def adopted(self):
        return bool(self.state.get("authkey"))

    @property
    def uptime(self):
        return int(time.monotonic() - self.boot)

    def public(self):
        return {
            "status": self.status,
            "controller": self.address,
            "source": self.method,
            "adopted": self.adopted,
            "last_inform": self.last_inform,
            "http": self.http,
            "count": self.count,
            "error": self.last_error,
            "locating": self.locating,
            "interval": self.interval,
            "received": self.state.get("received"),
            "applied": self.state.get("applied"),
            "fields": self.state.get("fields", {}),
            "config_error": self.state.get("config_error"),
            "settings": self.state.get("settings"),
        }

    def transition(self, status, error=""):
        if (status, error) != (self.status, self.last_error):
            self.journal.record("UniFi", status + (" · " + error if error else ""))
        self.status, self.last_error = status, error

    async def forget(self):
        self.state = {
            k: v for k, v in self.state.items() if k in ("mac", "firmware_version", "firmware_source")
        }
        save(self.file, self.state)
        self.locating = False
        self._tunnel = None
        self.modem.configure({})
        await self.network.apply(None)
        self._expires = 0
        self.transition("pending")
        self.journal.record("UniFi", "Forget · 已清除纳管凭据和隧道配置")
        self.interval = 5

    async def configure(self):
        """Reconcile desired state on startup, changes and retry. Never ACK failed work."""
        cfg = self.state.get("desired")
        if cfg is None:
            return
        failure = None
        t = None
        if cfg:
            try:
                t = Tunnel.create(*(cfg.get(key) for key in GRE_KEYS))
            except ValueError:
                failure = "invalid_tunnel"
        settings = self.state.get("desired_settings")
        if settings and settings.get("unparsed"):
            failure = "invalid_lte_settings"
        result = await self.network.apply(t)
        self._tunnel = t
        if result["state"] == "error":
            failure = result["error"]
        if failure:
            self.state["config_error"] = failure
            self.transition("config_error", failure)
        else:
            self.state.pop("config_error", None)
            self.state["applied"] = self.state["desired_version"]
            if settings is not None:
                self.state["settings"] = settings
                self.modem.configure(settings)
            self.transition("provisioning")
        save(self.file, self.state)

    async def setparam(self, msg, ip):
        mg = parse_kv(msg.get("mgmt_cfg", ""))
        kv = parse_kv(msg["system_cfg"]) if "system_cfg" in msg else None
        version = safe_version(
            msg.get("cfgversion") or mg.get("cfgversion") or self.state.get("received", "unknown")
        )
        key = mg.get("authkey")
        if key:
            if not re.fullmatch("[0-9a-fA-F]{32}", key):
                raise ValueError("invalid key")
            self.state.update(authkey=key, controller=ip)
        if not self.adopted:
            raise ValueError("missing management config")
        if "use_aes_gcm" in mg:
            self.state["gcm"] = mg["use_aes_gcm"] == "true"
        self.state["received"] = version
        if kv is not None:
            # Persist only necessary, bounded network fields. No raw mgmt_cfg/system_cfg or SIM secrets.
            self.state["fields"] = {
                k: "string" for k in list(kv)[:2048] if re.fullmatch(r"lte\.[a-z0-9_.-]{1,70}", k)
            }
            profile = parse_settings(kv)
            self.state["desired_settings"] = profile
            disabled = profile.get("enabled") is False or profile.get("profile_enabled") is False
            self.state["desired"] = {} if disabled else {k: kv[k][:64] for k in GRE_KEYS if k in kv}
            self.state["desired_version"] = version
            save(self.file, self.state)
            await self.configure()
        else:
            save(self.file, self.state)
            self.transition("adopting")
        self.interval = 3 if self.state.get("config_error") else 1

    async def handle(self, msg, ip):
        if not isinstance(msg, dict):
            raise TypeError("invalid response")
        kind = msg.get("_type")
        if kind == "noop":
            self.interval = max(2, min(300, int(msg.get("interval", 10))))
            if not self.adopted:
                self.transition("pending")
            elif self.state.get("config_error"):
                self.transition("config_error", self.state["config_error"])
            elif "applied" in self.state:
                self.transition("connected")
            else:
                self.transition("adopting")
                self.interval = min(self.interval, 3)
        elif kind == "setparam":
            await self.setparam(msg, ip)
        elif kind == "setdefault" and self.adopted:
            await self.forget()
        elif kind == "reboot" and self.adopted:
            await self.configure()
            self.journal.record("UniFi", "仅重新应用网络配置，宿主未重启")
        else:
            action = msg.get("cmd") if kind == "cmd" else kind
            if self.adopted and action in ("locate", "unlocate", "locate-on", "locate-off"):
                self.locating = action in ("locate", "locate-on") and msg.get("enabled", True) not in (
                    False,
                    "false",
                    "0",
                )
                self.journal.record("UniFi", "Locate " + ("on" if self.locating else "off"))
                self.interval = 1
            elif action == "upgrade" and self.adopted:
                version = msg.get("version")
                if isinstance(version, str) and re.fullmatch(
                    r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,5}(?:-[A-Za-z0-9.]{1,32})?(?:\.[0-9]{1,10})?(?:\+[A-Za-z0-9.-]{1,32})?",
                    version,
                ):
                    if self.state.get("firmware_version") != version:
                        self.state.update(firmware_version=version, firmware_source="controller")
                        save(self.file, self.state)
                        self.journal.record("UniFi", f"模拟固件更新 · 上报版本 {version}")
                        self.wake.set()
                    self.interval = 1
                else:
                    self.journal.record("UniFi", "升级请求缺少有效版本，已忽略")
            else:
                digest = hashlib.sha256(str(action).encode()).hexdigest()[:10]
                self.journal.record("UniFi", "未执行未知命令 #" + digest)

    async def targets(self):
        if self.adopted:
            return [(self.state["controller"], "已纳管")]
        if time.monotonic() >= self._expires:
            self._resolved = await asyncio.wait_for(asyncio.to_thread(self.resolve, self.lan), 10)
            self._expires = time.monotonic() + 60
        return self._resolved

    async def inform_once(self, client):
        self.http = None
        for ip, method in await self.targets():
            self.address, self.method = ip, method
            url = f"http://{ip}:8080/inform"
            key = self.state.get("authkey", inform.DEFAULT_AUTHKEY)
            data = json.dumps(self.payload.build(self, url)).encode()
            pkt = inform.encode(data, self.mac, key, gcm=self.state.get("gcm", True))
            try:
                async with client.post(
                    url,
                    data=pkt,
                    allow_redirects=False,
                    headers={
                        "Content-Type": "application/x-binary",
                        "User-Agent": "AirControl Agent v1.0",
                    },
                ) as resp:
                    self.http = resp.status
                    self.last_inform = int(time.time())
                    self.count += 1
                    if resp.status == 404 and not self.adopted:
                        self.transition("pending", "HTTP 404 · 等待 Adopt")
                        self.interval = 10
                        return
                    if resp.status != 200:
                        continue
                    data = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        if len(data) + len(chunk) > MAX_REPLY:
                            raise ValueError("oversize")
                        data.extend(chunk)
            except (aiohttp.ClientError, TimeoutError, OSError):
                continue
            reply = inform.decode(bytes(data), key)
            if self.adopted and self.state.get("gcm", True) and not reply.flags & inform.FLAG_GCM:
                raise ValueError("unexpected cipher")
            await self.handle(json.loads(reply.payload), ip)
            return
        raise ConnectionError("controller unavailable")

    async def maintenance(self):
        while True:
            await asyncio.sleep(3)
            async with self.lock:
                if self._tunnel:
                    previous = self.network.status["state"]
                    current = await self.network.apply(self._tunnel)
                    if previous != current["state"]:
                        self.journal.record("GRE", current["state"])
                        if current["state"] == "error":
                            self.state["config_error"] = current["error"]
                            self.transition("config_error", current["error"])
                            save(self.file, self.state)
                        elif self.state.get("config_error"):
                            await self.configure()
                            self.wake.set()

    async def run(self):
        await self.configure()
        connector = aiohttp.TCPConnector(local_addr=(self.lan.ip, 0))
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=8),
            auto_decompress=False,
            trust_env=False,
        ) as client:
            while True:
                self.wake.clear()
                try:
                    async with self.lock:
                        await self.inform_once(client)
                    self.failures = 0
                except (
                    ConnectionError,
                    TimeoutError,
                    inform.InformError,
                    ValueError,
                    TypeError,
                    AttributeError,
                    zlib.error,
                    OverflowError,
                    RecursionError,
                ) as exc:
                    self.failures = min(6, self.failures + 1)
                    self.interval = min(60, 2**self.failures)
                    self.transition(
                        "unreachable"
                        if isinstance(exc, (ConnectionError, TimeoutError))
                        else "protocol_error",
                        type(exc).__name__,
                    )
                try:
                    await asyncio.wait_for(self.wake.wait(), self.interval)
                except TimeoutError:
                    pass
