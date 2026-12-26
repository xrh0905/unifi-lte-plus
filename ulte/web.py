"""LAN HTTP console with a public, read-only OLED view and authenticated management."""

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import secrets
import time
from dataclasses import asdict
from pathlib import Path

from aiohttp import web

from . import FIRMWARE, MODEL, VERSION, auth
from .cellular.backend import Sim7600
from .modem import PLAYLIST, SCENES, MockModem
from .payload import preview_fields
from .store import atomic

STATIC = Path(__file__).parent / "static"
BODY = web.RequestKey("body", dict)
PRIVATE_LANS = tuple(
    ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
GUEST_PATHS = frozenset({"/", "/oled", "/style.css", "/app.js", "/api/oled"})


def lan_client(remote, network):
    """Only the actual TCP peer counts, including clients routed between private VLANs."""
    if not remote:
        return False
    ip = ipaddress.ip_address(remote)
    return ip in network or any(ip in net for net in PRIVATE_LANS)


def reset_password(directory):
    password = secrets.token_urlsafe(16)
    atomic(directory / "admin.hash", auth.hash_password(password).encode())
    print("仅在本机终端显示 · admin 密码", password, flush=True)


def csrf(token):
    return hashlib.sha256(("ulte:" + token).encode()).hexdigest()


class Console:
    def __init__(self, agent, discovery, panel, directory, port, *, loopback=False):
        self.agent, self.discovery, self.panel = agent, discovery, panel
        self.lan = agent.lan
        self.journal = agent.journal
        self.modem = agent.modem
        self.admin = directory / "admin.hash"
        self.sessions = auth.Sessions()
        self.saved = self.admin.read_text()
        self.loopback = loopback
        self.bind = "127.0.0.1" if loopback else self.lan.ip
        self.host = f"{self.bind}:{port}"
        self.playing = False
        self._login_lock = asyncio.Lock()
        self._replay = None
        # Keep UI code and its API together for the lifetime of this instance.
        self.assets = {
            url: ((STATIC / name).read_bytes(), kind)
            for url, name, kind in (
                ("/", "index.html", "text/html"),
                ("/oled", "oled.html", "text/html"),
                ("/app.js", "app.js", "application/javascript"),
                ("/style.css", "style.css", "text/css"),
            )
        }

    def check_credential(self):
        saved = self.admin.read_text()
        if self.saved != saved:
            self.sessions.clear()
            self.saved = saved

    @property
    def local(self):
        return self.loopback or (self.agent.standalone and self.lan.network.is_loopback)

    @web.middleware
    async def protect(self, request, handler):
        if self.local:
            if not request.remote or not ipaddress.ip_address(request.remote).is_loopback:
                raise web.HTTPForbidden()
        elif not lan_client(request.remote, self.lan.network):
            raise web.HTTPForbidden()
        if request.method in ("GET", "HEAD") and request.path in GUEST_PATHS:
            return await handler(request)
        self.check_credential()
        token = request.cookies.get(auth.COOKIE)
        private = request.path != "/api/login"
        if private and not self.sessions.valid(token):
            raise web.HTTPUnauthorized()
        if request.host != self.host and not (
            self.local and request.host == self.host.replace("127.0.0.1", "localhost")
        ):
            raise web.HTTPForbidden()
        if request.method == "POST":
            if (
                request.headers.get("Origin") != f"http://{request.host}"
                or request.content_type != "application/json"
            ):
                raise web.HTTPForbidden()
            if private and not secrets.compare_digest(
                request.headers.get("X-CSRF", "").encode(), csrf(token).encode()
            ):
                raise web.HTTPForbidden()
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise TypeError()
            except (ValueError, TypeError, RecursionError):
                raise web.HTTPBadRequest() from None
            request[BODY] = body
        return await handler(request)

    async def headers(self, request, response):
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
            }
        )

    async def static(self, request):
        content, kind = self.assets[request.path]
        return web.Response(body=content, content_type=kind, charset="utf-8")

    async def login(self, request):
        ip = request.remote
        pw = request[BODY].get("password")
        if not isinstance(pw, str) or len(pw) > 256:
            raise web.HTTPBadRequest()
        async with self._login_lock:
            if self.sessions.locked(ip):
                raise web.HTTPTooManyRequests()
            if not await asyncio.to_thread(auth.verify_password, pw, self.saved):
                self.sessions.failed(ip)
                raise web.HTTPUnauthorized()
            self.sessions.succeeded(ip)
            self.sessions.drop(request.cookies.get(auth.COOKIE))
            token = self.sessions.create()
        resp = web.json_response({"csrf": csrf(token)})
        resp.set_cookie(auth.COOKIE, token, httponly=True, samesite="Strict", path="/")
        return resp

    async def logout(self, request):
        self.sessions.drop(request.cookies.get(auth.COOKIE))
        response = web.json_response({"ok": True})
        response.set_cookie(auth.COOKIE, "", path="/", httponly=True, samesite="Strict", max_age=0)
        return response

    def frame(self):
        agent = self.agent
        now = time.monotonic()
        rendered = self.panel.render(
            agent.radio,
            now=now,
            locating=agent.locating,
            locate_phase=now - agent.locate_started,
            configured=agent.lte_configured,
            first_config_age=now - agent.first_config if agent.first_config is not None else None,
            lan_ip=agent.lan.ip,
            mac=agent.mac,
        )
        if not rendered:
            return {"installed": False, "locating": agent.locating}
        page, raw = rendered
        return {
            "installed": True,
            "locating": agent.locating,
            "id": page,
            "width": 64,
            "height": 128,
            "data": base64.b64encode(raw).decode(),
        }

    def snapshot(self):
        a = self.agent
        seconds = a.uptime
        controls = self.modem.controls() if isinstance(self.modem, Sim7600) else None
        if controls and not self.local:
            # A separate, local listener shares the modem, never the session or control nonce.
            controls.update(enabled=False, id=None, actions=[])
        return {
            "device": {
                "version": VERSION,
                "firmware": a.firmware,
                "base": FIRMWARE,
                "firmware_source": a.state.get("firmware_source", "builtin"),
                "model": MODEL,
                "hostname": a.hostname,
                "mac": a.mac,
                "ip": self.lan.ip,
                "interface": self.lan.name,
                "uptime": seconds,
                "service_uptime": a.service_uptime,
            },
            "statistics": a.host_stats.sample(seconds),
            "modem": a.radio.public(),
            "lte_report": preview_fields(a.radio),
            "standalone": a.standalone,
            "control": controls,
            "mock": isinstance(self.modem, MockModem),
            "usage_known": bool(a.radio.usage_period),
            "scenes": SCENES,
            "playing": self.playing,
            "result": asdict(self.modem.last) if self.modem.last else None,
            "controller": a.public(),
            "tunnel": a.network.status,
            "discovery": {"sent": self.discovery.sent, "received": self.discovery.received},
            "oled": self.frame(),
            "events": list(self.journal.entries)[:24],
        }

    async def status(self, request):
        return web.json_response({**self.snapshot(), "csrf": csrf(request.cookies[auth.COOKIE])})

    async def oled(self, request):
        return web.json_response(self.frame())

    async def locate(self, request):
        enabled = request[BODY].get("enabled")
        if not isinstance(enabled, bool):
            raise web.HTTPBadRequest()
        self.agent.set_locating(enabled, "Web")
        return web.json_response({"locating": enabled})

    async def set_inform(self, request):
        if self.agent.standalone:
            raise web.HTTPForbidden()
        body = request[BODY]
        if set(body) != {"url"}:
            raise web.HTTPBadRequest()
        try:
            url = await self.agent.set_inform(body["url"])
        except ValueError:
            raise web.HTTPBadRequest() from None
        return web.json_response({"url": url})

    async def diagnostic(self, request):
        info = self.snapshot()
        report = {k: info[k] for k in ("events", "discovery", "result", "statistics")}
        for key, skip in (
            ("device", ("mac", "ip", "interface")),
            ("controller", ("controller", "inform_url", "settings", "pending_settings")),
            ("tunnel", ("local", "peer", "outer_local", "outer_peer")),
            ("oled", ("data",)),
        ):
            report[key] = {k: v for k, v in info[key].items() if k not in skip}
        report["modem"] = self.agent.radio.public(diagnostic=True)
        report["events"] = list(self.journal.entries)
        report["exported_at"] = int(time.time())
        return web.json_response(
            report, headers={"Content-Disposition": 'attachment; filename="ulte-report.json"'}
        )

    async def events(self, request):
        response = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "X-Accel-Buffering": "no"}
        )
        await response.prepare(request)
        token = request.cookies[auth.COOKIE]
        try:
            while self.sessions.valid(token):
                self.check_credential()
                if not self.sessions.valid(token):
                    break
                snapshot = self.snapshot()
                data = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
                await asyncio.wait_for(response.write(f"data: {data}\n\n".encode()), 5)
                page = snapshot["oled"].get("id", 0)
                await asyncio.sleep(
                    0.25 if 11 <= page <= 18 or 23 <= page <= 26 or 37 <= page <= 44 else 1
                )
        except (ConnectionError, TimeoutError):
            pass
        return response

    async def play(self):
        try:
            for scene in PLAYLIST:
                self.modem.command("scene", scene, secrets.token_hex(12))
                self.journal.record("Mock", SCENES[scene])
                await asyncio.sleep(3)
        finally:
            self.playing = False

    async def stop_replay(self):
        if self._replay and not self._replay.done():
            self._replay.cancel()
            await asyncio.gather(self._replay, return_exceptions=True)
        self.playing = False

    async def mock(self, request):
        if not isinstance(self.modem, MockModem):
            raise web.HTTPForbidden()
        body = request[BODY]
        action, value, rid = body.get("action"), body.get("value", ""), body.get("id")
        if not all(isinstance(x, str) for x in (action, value, rid)) or not re.fullmatch(
            "[A-Za-z0-9_-]{1,64}", rid
        ):
            raise web.HTTPBadRequest()
        if action == "repeat":
            if not self.modem.last:
                raise web.HTTPConflict()
            self.journal.record("Mock", "重复请求 · 复用已保存的结果")
            return web.json_response(asdict(self.modem.last))
        if old := self.modem.result(rid):
            return web.json_response(asdict(old))
        if action == "advance":
            step = self.agent.public()["reports"]["next"]
            if not step or str(step["amount"]) != value:
                raise web.HTTPConflict()
        if action == "locate":
            self.agent.set_locating(not self.agent.locating, "Web")
            return web.json_response({"ok": True})
        await self.stop_replay()
        if action == "play":
            self.playing = True
            self._replay = asyncio.create_task(self.play())
        elif action != "stop":
            try:
                result = self.modem.command(action, value, rid)
            except ValueError:
                raise web.HTTPBadRequest() from None
            self.journal.record("Mock", SCENES[self.agent.radio.scene] + " · " + result.outcome)
            return web.json_response(asdict(result))
        return web.json_response({"ok": True})

    async def cellular(self, request):
        if not (self.local and isinstance(self.modem, Sim7600) and self.modem.control):
            raise web.HTTPForbidden()
        body = request[BODY]
        action, rid = body.get("action"), body.get("id")
        if (
            set(body) - {"action", "id", "value"}
            or action not in ("connect", "disconnect", "unlock")
            or not isinstance(rid, str)
            or not re.fullmatch("[0-9a-f]{32}", rid)
        ):
            raise web.HTTPBadRequest()
        try:
            result = await self.modem.command(action, body.get("value", {}), rid)
        except ValueError:
            raise web.HTTPConflict() from None
        self.journal.record("SIM7600", result.action + " · " + result.outcome)
        return web.json_response(asdict(result))

    def app(self):
        app = web.Application(middlewares=[self.protect], client_max_size=4096)
        app.on_response_prepare.append(self.headers)
        app.add_routes([web.get(p, self.static) for p in ("/", "/oled", "/app.js", "/style.css")])
        app.add_routes(
            [
                web.post("/api/login", self.login),
                web.post("/api/logout", self.logout),
                web.get("/api/status", self.status),
                web.get("/api/events", self.events, allow_head=False),
                web.get("/api/oled", self.oled),
                web.post("/api/locate", self.locate),
                web.post("/api/set-inform", self.set_inform),
                web.get("/api/diagnostics", self.diagnostic),
                web.post("/api/mock", self.mock),
                web.post("/api/modem", self.cellular),
            ]
        )
        return app
