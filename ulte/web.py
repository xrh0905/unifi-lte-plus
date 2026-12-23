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

from . import FIRMWARE, HOST, MODEL, VERSION, auth
from .modem import PLAYLIST, SCENES, MockModem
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
    def __init__(self, agent, discovery, panel, directory, port):
        self.agent, self.discovery, self.panel = agent, discovery, panel
        self.lan = agent.lan
        self.journal = agent.journal
        self.modem = agent.modem
        self.admin = directory / "admin.hash"
        self.sessions = auth.Sessions()
        self.saved = self.admin.read_text()
        self.host = f"{self.lan.ip}:{port}"
        self.playing = False
        self._login_lock = asyncio.Lock()
        self._replay = None

    def check_credential(self):
        saved = self.admin.read_text()
        if self.saved != saved:
            self.sessions.clear()
            self.saved = saved

    @web.middleware
    async def protect(self, request, handler):
        if not lan_client(request.remote, self.lan.network):
            raise web.HTTPForbidden()
        if request.method in ("GET", "HEAD") and request.path in GUEST_PATHS:
            return await handler(request)
        self.check_credential()
        token = request.cookies.get(auth.COOKIE)
        private = request.path != "/api/login"
        if private and not self.sessions.valid(token):
            raise web.HTTPUnauthorized()
        if request.host != self.host:
            raise web.HTTPForbidden()
        if request.method == "POST":
            if (
                request.headers.get("Origin") != f"http://{self.host}"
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
        name = {
            "/": "index.html",
            "/oled": "oled.html",
            "/style.css": "style.css",
            "/app.js": "app.js",
        }[request.path]
        return web.FileResponse(STATIC / name)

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
        rendered = self.panel.render(
            agent.radio,
            phase=int(time.time() - agent.radio.timestamp),
            locating=agent.locating,
            locate_phase=int(time.monotonic() - agent.locate_started),
            adoption=agent.status,
            progress=50 if agent.adopted else 0,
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
        return {
            "device": {
                "version": VERSION,
                "firmware": a.firmware,
                "base": FIRMWARE,
                "firmware_source": a.state.get("firmware_source", "builtin"),
                "model": MODEL,
                "hostname": HOST,
                "mac": a.mac,
                "ip": self.lan.ip,
                "interface": self.lan.name,
                "uptime": a.uptime,
            },
            "modem": {
                k: v
                for k, v in asdict(a.radio).items()
                if k not in ("imei", "iccid", "device", "usage_period")
            },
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

    async def diagnostic(self, request):
        info = self.snapshot()
        report = {k: info[k] for k in ("events", "discovery", "result")}
        for key, skip in (
            ("device", ("mac", "ip", "interface")),
            ("controller", ("controller", "settings")),
            ("tunnel", ("local", "peer", "outer_local", "outer_peer")),
            ("oled", ("data",)),
            ("modem", ("ip", "device")),
        ):
            report[key] = {k: v for k, v in info[key].items() if k not in skip}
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
                data = json.dumps(self.snapshot(), ensure_ascii=False, separators=(",", ":"))
                await asyncio.wait_for(response.write(f"data: {data}\n\n".encode()), 5)
                await asyncio.sleep(1)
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
                web.get("/api/diagnostics", self.diagnostic),
                web.post("/api/mock", self.mock),
            ]
        )
        return app
