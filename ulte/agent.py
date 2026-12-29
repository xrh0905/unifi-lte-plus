"""UniFi inform state machine, adapted from uhg/agent.py for ULTEPEU and asyncio."""

import asyncio
import hashlib
import json
import re
import time
import zlib
from dataclasses import replace

import aiohttp

from . import FIRMWARE, HOST, discovery, inform
from .controller import InformTarget
from .events import Reports
from .modem import MockModem, ModemBackend, Snapshot
from .nethelper import Tunnel
from .payload import Payload
from .settings import parse_settings, profile_command
from .store import save
from .system import HostStats, uptime

GRE_KEYS = ("lte.gre.tunnel.ip", "lte.gre.tunnel.netmask", "lte.gre.tunnel.peer")
MAX_REPLY = 2 * 1024**2
LOCATE_ON = ("set-locate", "locate", "locate-on")
LOCATE_OFF = ("unset-locate", "unlocate", "locate-off")
LTE_COMMANDS = ("lte-verify-pin", "lte-set-profile", "lte-check-connectivity", "lte-reset-usage")
PROTOCOL_ERRORS = (
    ConnectionError,
    TimeoutError,
    inform.InformError,
    ValueError,
    TypeError,
    AttributeError,
    zlib.error,
    OverflowError,
    RecursionError,
)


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
    def __init__(
        self,
        lan,
        modem: ModemBackend,
        network,
        journal,
        directory,
        resolve=discovery.candidates,
        *,
        standalone=False,
    ):
        self.lan, self.modem, self.network, self.journal = lan, modem, network, journal
        self.resolve = resolve
        self.standalone = standalone
        self.file = directory / "adoption.json"
        self.state = json.loads(self.file.read_text()) if not standalone and self.file.exists() else {}
        self.needs_credentials = bool(
            getattr(modem, "managed_data", False)
            and self.state.get("desired_settings", {}).get("username_configured")
        )
        self.manual = (
            InformTarget.parse(self.state["inform_url"], lan) if self.state.get("inform_url") else None
        )
        self.force_inform = False
        self.mac = self.state.setdefault("mac", lan.mac)
        if not standalone:
            save(self.file, self.state)
        self.boot = time.monotonic()
        self.locating = False
        self.locate_started = 0
        self.locate_until = 0
        self.first_config = None
        # ultedisplayd latches reception of lte.1.status, regardless of its
        # enabled value. A previously pending profile may be applied on restart.
        self.lte_configured = any(
            "profile_enabled" in self.state.get(name, {}) for name in ("settings", "desired_settings")
        )
        self.last_lte_command = None
        self.last_locate = None
        self.status = "disabled" if standalone else "discovering"
        self.http = None
        self.address = None
        self.method = None
        self.last_inform = None
        self.interval = 3
        self.failures = 0
        self.payload = Payload()
        self.host_stats = HostStats(lan.name)
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.last_error = ""
        self.count = 0
        self._resolved = []
        self._expires = 0
        self._tunnel = None
        self._shaping = {}
        self._probed = None
        self.radio = modem.read()
        self.reports = Reports(self.state.setdefault("reports", {}), journal)
        self.unsubscribe = modem.subscribe(self.changed)

    def accept(self, new: Snapshot):
        old = self.radio
        if new.generation < old.generation or (
            new.generation == old.generation
            and (
                new.timestamp < old.timestamp
                or (new.source, new.device) != (old.source, old.device)
                or (old.iccid and new.iccid and old.iccid != new.iccid)
            )
        ):
            self.journal.record("LTE", "忽略过期或身份不匹配的模组快照")
            return False
        self.radio = new
        return True

    def changed(self, new: Snapshot):
        old = self.radio
        if old == new or not self.accept(new):
            return
        if (old.scene, old.issue, old.generation) != (new.scene, new.issue, new.generation):
            self.journal.record("LTE", new.scene + (" · " + new.issue if new.issue else ""))
        pending = (
            self.adopted
            and "settings" in self.state
            and self.reports.observe(old, new, self.state["settings"])
        )
        if pending:
            save(self.file, self.state)
        # Do not increase inform frequency for counter samples or radio noise alone.
        if pending or (old.scene, old.generation, old.bars, old.failover, old.saving) != (
            new.scene,
            new.generation,
            new.bars,
            new.failover,
            new.saving,
        ):
            self.wake.set()

    @property
    def hostname(self):
        return HOST if self.radio.source == "mock" else "ULTE-Plus"

    @property
    def firmware(self):
        return self.state.get("firmware_version", FIRMWARE)

    @property
    def adopted(self):
        return bool(self.state.get("authkey"))

    @property
    def uptime(self):
        return uptime()

    @property
    def service_uptime(self):
        return int(time.monotonic() - self.boot)

    def public(self):
        return {
            "status": self.status,
            "controller": self.address,
            "inform_url": self.manual.url() if self.manual else None,
            "source": self.method,
            "adopted": self.adopted,
            "last_inform": self.last_inform,
            "http": self.http,
            "count": self.count,
            "error": self.last_error,
            "locating": self.locating,
            "last_locate": self.last_locate,
            "last_lte_command": self.last_lte_command,
            "interval": self.interval,
            "received": self.state.get("received"),
            "applied": self.state.get("applied"),
            "fields": self.state.get("fields", {}),
            "config_error": self.state.get("config_error"),
            "settings": self.state.get("settings"),
            "pending_settings": self.state.get("desired_settings")
            if self.state.get("config_error")
            else None,
            "reports": self.reports.public(self.radio, self.state.get("settings", {})),
        }

    def transition(self, status, error=""):
        if (status, error) != (self.status, self.last_error):
            self.journal.record("UniFi", status + (" · " + error if error else ""))
        self.status, self.last_error = status, error

    def set_locating(self, active, origin, command=None):
        self.last_locate = {"source": origin, "command": command, "time": int(time.time())}
        self.locate_until = time.monotonic() + 30 if active and command == "locate" else 0
        if self.locating == active:
            return
        self.locating = active
        self.locate_started = time.monotonic() if active else 0
        self.journal.record(origin, "开始定位" if active else "停止定位")
        self.wake.set()

    async def apply_profile(self, settings):
        before = self.radio
        try:
            async with asyncio.timeout(8):
                readback = await self.modem.configure(settings)
        except (OSError, ValueError):
            return False
        if not isinstance(readback, Snapshot) or (
            before.source,
            before.device,
            before.iccid,
            before.generation,
        ) != (readback.source, readback.device, readback.iccid, readback.generation):
            return False
        return self.accept(readback)

    async def forget(self):
        self.state = {
            k: v for k, v in self.state.items() if k in ("mac", "firmware_version", "firmware_source")
        }
        self.reports = Reports(self.state.setdefault("reports", {}), self.journal)
        self.manual = None
        self.needs_credentials = False
        self.address = self.method = None
        save(self.file, self.state)
        self.locating = False
        self.last_locate = None
        self.last_lte_command = None
        self.locate_until = 0
        self.first_config = None
        self.lte_configured = False
        self._tunnel = None
        self._probed = None
        await self._apply_network(None)
        if not await self.apply_profile({}):
            self.journal.record("LTE", "模组清除配置未确认")
        self._expires = 0
        self.transition("pending")
        self.journal.record("UniFi", "Forget · 已清除纳管凭据和隧道配置")
        self.interval = 5

    async def _apply_network(self, tunnel):
        if not getattr(self.modem, "managed_data", False):
            return await self.network.apply(tunnel)
        before = self.modem.read()
        policy, triggers = self.modem.shaping() if tunnel else ({}, [])
        if policy:
            result = await self.network.apply(tunnel, shaping=policy)
        else:
            result = await self.network.apply(tunnel)
        shaping = dict(result.get("shaping", {}))
        current = self.modem.read()
        same = (
            current.generation == before.generation
            and current.owned
            and current.connected
            and (current.interface, current.ip) == (before.interface, before.ip)
        )
        if policy:
            shaping["triggers"] = triggers
            if not same or result["state"] != "up":
                shaping["error"] = "shaping_failed"
            for direction in ("tx", "rx"):
                item = shaping.get(direction, {})
                if policy[direction] != item.get("rate", 0):
                    shaping["error"] = "shaping_failed"
                    shaping[direction] = {**item, "error": "rate_unconfirmed"}
            result["shaping"] = shaping
        self.modem.confirm_saving(bool(same and policy and not shaping.get("error")))
        if self._shaping != shaping:
            self._shaping = shaping
            details = []
            for key, label in (("tx", "上行"), ("rx", "下行")):
                item = shaping.get(key, {})
                if item.get("algorithm"):
                    note = f" · 已降级 ({item['reason']})" if item["degraded"] else ""
                    details.append(f"{label} {item['rate']} kbit/s {item['algorithm']}{note}")
            if shaping.get("error"):
                details.append("限速失败，等待重试")
            self.journal.record("LTE", " · ".join(details) or "已解除限速")
        return result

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
        if not failure and settings is not None and not await self.apply_profile(settings):
            failure = "modem_not_confirmed"
        result = await self._apply_network(t)
        self._tunnel = t
        if result["state"] == "error":
            failure = result["error"]
        elif not failure and result.get("shaping", {}).get("error"):
            failure = "shaping_failed"
        if failure:
            self.state["config_error"] = failure
            self.transition("config_error", failure)
        else:
            self.state.pop("config_error", None)
            self.state["applied"] = self.state["desired_version"]
            if settings is not None:
                self.state["settings"] = settings
                self.lte_configured |= "profile_enabled" in settings
                self.reports.observe(None, self.radio, settings)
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
        if mg.get("cfgversion") and self.state.get("received", "?") == "?" and version != "?":
            self.first_config = time.monotonic()
        self.state["received"] = version
        if kv is not None:
            # Persist only necessary, bounded network fields. No raw mgmt_cfg/system_cfg or SIM secrets.
            self.state["fields"] = {
                k: "string" for k in list(kv)[:2048] if re.fullmatch(r"lte\.[a-z0-9_.-]{1,70}", k)
            }
            self.lte_configured |= bool(kv.get("lte.1.status"))
            profile = parse_settings(kv)
            if hasattr(self.modem, "profile_credentials"):
                self.modem.profile_credentials(
                    kv.get("lte.1.username", ""), kv.get("lte.1.password", "")
                )
            self.needs_credentials = False
            self.state["desired_settings"] = profile
            disabled = profile.get("enabled") is False or profile.get("profile_enabled") is False
            self.state["desired"] = {} if disabled else {k: kv[k][:64] for k in GRE_KEYS if k in kv}
            self.state["desired_version"] = version
            save(self.file, self.state)
            if profile["pin_requested"] and profile["pin_configured"] and self.radio.sim == "pin":
                await self.lte_command("lte-verify-pin", {"lte-pin-code": kv["lte.simpin.pin"]})
            await self.configure()
        else:
            save(self.file, self.state)
            self.transition("adopting")
        self.interval = 3 if self.state.get("config_error") else 1

    async def lte_command(self, action, msg):
        """Handle known LTE actions only after the controller has adopted this device."""
        outcome = "unverified"
        simulated = isinstance(self.modem, MockModem)
        if action == "lte-verify-pin":
            pin = msg.get("lte-pin-code")
            outcome = (
                "local_only" if isinstance(pin, str) and re.fullmatch("[0-9]{4,8}", pin) else "invalid"
            )
            if outcome == "local_only" and hasattr(self.modem, "controller_pin"):
                outcome = await self.modem.controller_pin(pin)
        elif action == "lte-set-profile":
            try:
                profile = profile_command(msg)
            except ValueError:
                outcome = "invalid"
            else:
                if self.state.get("config_error") or "settings" not in self.state:
                    outcome = "not_ready"
                elif hasattr(self.modem, "controller_profile"):
                    outcome = await self.modem.controller_profile(
                        profile, msg.get("lte-username", ""), msg.get("lte-password", "")
                    )
                elif simulated:
                    # An ephemeral override. A new setparam restores controller policy.
                    proposed = {**self.state["settings"], **profile}
                    if await self.apply_profile(proposed) and self.radio.apn == profile["apn"]:
                        outcome = "simulated"
        elif action == "lte-check-connectivity" and "settings" in self.state:
            outcome = await self.check_connectivity()
        self.last_lte_command = {"action": action, "outcome": outcome, "time": int(time.time())}
        self.journal.record("UniFi", action + " · " + outcome)
        self.interval = 1

    async def check_connectivity(self):
        sample = self.radio
        if isinstance(self.modem, MockModem):
            outcome = "simulated"
        elif hasattr(self.network, "check_connectivity"):
            self._probed = sample.generation
            reachable = await self.network.check_connectivity()
            if sample.generation != self.radio.generation:
                return "unconfirmed"
            outcome = {True: "ok", False: "unreachable", None: "unconfirmed"}[reachable]
            sample = replace(self.radio, reachable=reachable)
        else:
            return "unverified"
        if self.reports.connectivity(sample):
            save(self.file, self.state)
            self.wake.set()
        return outcome

    async def check_new_session(self):
        # uiwwand_event.sh invokes the same check once after bringing up
        # the tunnel on EVENT_CONNECTED. Never poll it on every heartbeat.
        if (
            self.radio.owned
            and self.radio.connected
            and self.adopted
            and self.radio.generation != self._probed
            and "settings" in self.state
            and self.network.status.get("mode") == "forward"
            and self.network.status["state"] == "up"
        ):
            outcome = await self.check_connectivity()
            if outcome != "ok":
                self.journal.record("LTE", "连接检查 · " + outcome)

    async def handle(self, msg, ip):
        if not isinstance(msg, dict):
            raise TypeError("invalid response")
        kind = msg.get("_type")
        if kind == "noop":
            self.interval = max(10, min(300, int(msg.get("interval", 10))))
            if self.locating:
                self.interval = min(3, self.interval)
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
            if self.adopted and action in LOCATE_ON + LOCATE_OFF:
                enabled = action in LOCATE_ON and msg.get("enabled", True) not in (False, "false", "0")
                self.set_locating(enabled, "UniFi", action)
                self.interval = 1
            elif self.adopted and kind == "cmd" and action in LTE_COMMANDS:
                await self.lte_command(action, msg)
            elif action == "upgrade" and self.adopted:
                version = msg.get("version")
                if isinstance(version, str) and re.fullmatch(
                    r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,5}(?:-[A-Za-z0-9.]{1,32})?(?:\.[0-9]{1,10})?(?:\+[A-Za-z0-9.-]{1,32})?",
                    version,
                ):
                    if self.firmware != version:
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

    async def set_inform(self, value):
        """Apply a manual endpoint or null for automatic selection. Never clear adoption."""
        if self.standalone:
            raise ValueError("disabled")
        target = None if value is None else InformTarget.parse(value, self.lan)
        async with self.lock:
            updated = dict(self.state)
            if target is None:
                updated.pop("inform_url", None)
            else:
                updated["inform_url"] = target.url()
            save(self.file, updated)
            self.state = updated
            self.manual = target
            self.address = self.method = self.last_inform = self.http = None
            self._expires = self.failures = 0
            self.force_inform = True
            self.transition("discovering")
            self.journal.record("UniFi", "手动指定 inform 地址" if target else "恢复默认 inform 地址")
            self.wake.set()
        return target.url() if target else None

    async def targets(self):
        if self.standalone:
            return []
        if self.manual:
            if time.monotonic() >= self._expires:
                self.address, self.method = None, "set-inform"
                addresses = await self.manual.resolve(self.lan)
                self._resolved = [(ip, "set-inform") for ip in addresses]
                self._expires = time.monotonic() + 60
            return self._resolved
        if self.adopted:
            return [(self.state["controller"], "已纳管")]
        if time.monotonic() >= self._expires:
            self._resolved = await asyncio.wait_for(asyncio.to_thread(self.resolve, self.lan), 10)
            self._expires = time.monotonic() + 60
        return self._resolved

    async def exchange(self, client, ip, notification=None):
        target = self.manual or InformTarget(ip, 8080, "http")
        url = target.url()
        key = self.state.get("authkey", inform.DEFAULT_AUTHKEY)
        data = json.dumps(self.payload.build(self, url, notification)).encode()
        pkt = inform.encode(data, self.mac, key, gcm=self.state.get("gcm", True))
        try:
            async with client.post(
                target.url(ip),
                server_hostname=target.host if target.scheme == "https" else None,
                data=pkt,
                allow_redirects=False,
                headers={
                    "Host": target.authority,
                    "Content-Type": "application/x-binary",
                    "User-Agent": "AirControl Agent v1.0",
                },
            ) as resp:
                if notification is None:
                    self.http = resp.status
                    self.last_inform = int(time.time())
                    self.count += 1
                if resp.status != 200:
                    return resp.status, None
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    if len(data) + len(chunk) > MAX_REPLY:
                        raise ValueError("oversize")
                    data.extend(chunk)
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise ConnectionError("controller unavailable") from exc
        reply = inform.decode(bytes(data), key)
        if self.adopted and self.state.get("gcm", True) and not reply.flags & inform.FLAG_GCM:
            raise ValueError("unexpected cipher")
        return 200, json.loads(reply.payload)

    async def inform_once(self, client):
        self.http = None
        for ip, method in await self.targets():
            self.address, self.method = ip, method
            try:
                status, reply = await self.exchange(client, ip)
            except ConnectionError:
                continue
            if status == 404 and not self.adopted:
                self.transition("pending", "HTTP 404 · 等待 Adopt")
                self.interval = 10
                return
            if status == 200:
                await self.handle(reply, ip)
                return
        raise ConnectionError("controller unavailable")

    async def report_once(self, client):
        reports = self.reports
        if reports.expire():
            save(self.file, self.state)
        if (
            not self.adopted
            or self.status != "connected"
            or not reports.queue
            or time.monotonic() < reports.retry_at
        ):
            return
        item = reports.queue[0]
        try:
            ip = self.address if self.manual else self.state["controller"]
            if not ip:
                return
            status, reply = await self.exchange(client, ip, item["payload"])
            if status != 200:
                reports.failed(item, f"HTTP {status}")
            elif isinstance(reply, dict) and reply.get("_type") == "noop":
                reports.acknowledge(item)
                save(self.file, self.state)
            else:
                reports.failed(item, "未确认事件")
        except PROTOCOL_ERRORS as exc:
            reports.failed(item, type(exc).__name__)

    async def _maintain_network(self):
        previous = self.network.status["state"]
        current = await self._apply_network(self._tunnel)
        await self.check_new_session()
        if previous != current["state"]:
            self.journal.record("GRE", current["state"])
        failure = current.get("error") or current.get("shaping", {}).get("error")
        pending = self.state.get("config_error")
        if failure:
            if pending != failure and pending != "invalid_lte_settings":
                self.state["config_error"] = failure
                self.transition("config_error", failure)
                save(self.file, self.state)
        elif pending and (previous != current["state"] or pending == "shaping_failed"):
            await self.configure()
            self.wake.set()

    async def maintenance(self):
        while True:
            await asyncio.sleep(3)
            async with self.lock:
                if self.locate_until and time.monotonic() >= self.locate_until:
                    self.set_locating(False, "UniFi", "locate-timeout")
                if self.state.get("config_error") == "modem_not_confirmed" and not getattr(
                    self.modem, "busy", False
                ):
                    await self.configure()
                    if not self.state.get("config_error"):
                        self.wake.set()
                    continue
                if self._tunnel:
                    await self._maintain_network()

    async def run(self):
        await self.configure()
        connector = aiohttp.TCPConnector(local_addr=(self.lan.ip, 0))
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=8),
            auto_decompress=False,
            trust_env=False,
        ) as client:
            next_inform = earliest_inform = next_report = 0
            while True:
                # Coalesce bursts of modem signals without bypassing a retry backoff.
                if self.wake.is_set():
                    self.wake.clear()
                    next_inform = 0 if self.force_inform else min(next_inform, earliest_inform)
                    self.force_inform = False
                if time.monotonic() >= next_inform:
                    try:
                        async with self.lock:
                            await self.inform_once(client)
                        self.failures = 0
                    except PROTOCOL_ERRORS as exc:
                        self.failures = min(6, self.failures + 1)
                        self.interval = min(60, 2**self.failures)
                        self.transition(
                            "unreachable"
                            if isinstance(exc, (ConnectionError, TimeoutError))
                            else "protocol_error",
                            "controller_dns" if exc.args == ("controller_dns",) else type(exc).__name__,
                        )
                    next_inform = time.monotonic() + self.interval
                    earliest_inform = next_inform if self.failures else time.monotonic() + 1
                if self.reports.queue and time.monotonic() >= next_report:
                    async with self.lock:
                        await self.report_once(client)
                    next_report = time.monotonic() + 1
                deadline = next_inform
                if self.status == "connected" and self.reports.queue:
                    deadline = min(deadline, max(next_report, self.reports.retry_at))
                try:
                    await asyncio.wait_for(self.wake.wait(), deadline - time.monotonic())
                except TimeoutError:
                    pass
