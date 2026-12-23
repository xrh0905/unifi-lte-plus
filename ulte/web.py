"""LAN-only HTTPS console. Static assets are bundled, the OEM frame is authenticated."""

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import secrets
import ssl
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from . import FIRMWARE, HOST, MODEL, VERSION, auth
from .modem import PLAYLIST, SCENES
from .oled import SHA
from .store import atomic

STATIC = Path(__file__).parent / "static"
BODY = web.RequestKey("body", dict)


def reset_password(directory):
    password = secrets.token_urlsafe(16)
    atomic(directory / "admin.hash", auth.hash_password(password).encode())
    print("仅在本机终端显示 · admin 密码", password, flush=True)


def tls(directory, ip):
    path = directory / "https.pem"
    regenerate = True
    now = datetime.now(UTC)
    address = x509.IPAddress(ipaddress.ip_address(ip))
    if path.exists():
        cert = x509.load_pem_x509_certificate(path.read_bytes())
        regenerate = (
            cert.not_valid_after_utc < now + timedelta(days=1)
            or address not in cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        )
    if regenerate:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([address]), critical=False)
            .sign(key, hashes.SHA256())
        )
        atomic(
            path,
            cert.public_bytes(serialization.Encoding.PEM)
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(path)
    return context, cert.fingerprint(hashes.SHA256()).hex()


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
        if (
            request.host != self.host
            or not request.remote
            or ipaddress.ip_address(request.remote) not in self.lan.network
        ):
            raise web.HTTPForbidden()
        self.check_credential()
        token = request.cookies.get(auth.COOKIE)
        private = request.path not in ("/", "/app.js", "/style.css", "/api/login")
        if private and not self.sessions.valid(token):
            raise web.HTTPUnauthorized()
        if request.method == "POST":
            if (
                request.headers.get("Origin") != f"https://{self.host}"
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
        name = {"/": "index.html", "/style.css": "style.css", "/app.js": "app.js"}[request.path]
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
        resp.set_cookie(auth.COOKIE, token, httponly=True, secure=True, samesite="Strict", path="/")
        return resp

    async def logout(self, request):
        self.sessions.drop(request.cookies.get(auth.COOKIE))
        response = web.json_response({"ok": True})
        response.set_cookie(
            auth.COOKIE, "", path="/", secure=True, httponly=True, samesite="Strict", max_age=0
        )
        return response

    def frame(self):
        agent = self.agent
        rendered = self.panel.render(
            self.modem.read(),
            phase=int(time.time() - self.modem.read().timestamp),
            locating=agent.locating,
            adoption=agent.status,
            progress=50 if agent.adopted else 0,
        )
        if not rendered:
            return {"installed": False}
        page, raw = rendered
        return {
            "installed": True,
            "id": page,
            "width": 64,
            "height": 128,
            "data": base64.b64encode(raw).decode(),
            "source": SHA,
            "verified": False,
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
            "modem": {k: v for k, v in asdict(self.modem.read()).items() if k not in ("imei", "iccid")},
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
                await asyncio.sleep(3)
        finally:
            self.playing = False

    async def stop_replay(self):
        if self._replay and not self._replay.done():
            self._replay.cancel()
            await asyncio.gather(self._replay, return_exceptions=True)
        self.playing = False

    async def mock(self, request):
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
        await self.stop_replay()
        if action == "play":
            self.playing = True
            self._replay = asyncio.create_task(self.play())
        elif action == "locate":
            self.agent.locating = not self.agent.locating
            self.agent.wake.set()
            self.journal.record("OLED", "Locate " + ("on" if self.agent.locating else "off"))
        elif action != "stop":
            try:
                result = self.modem.command(action, value, rid)
            except ValueError:
                raise web.HTTPBadRequest() from None
            return web.json_response(asdict(result))
        return web.json_response({"ok": True})

    def app(self):
        app = web.Application(middlewares=[self.protect], client_max_size=4096)
        app.on_response_prepare.append(self.headers)
        app.add_routes([web.get(p, self.static) for p in ("/", "/app.js", "/style.css")])
        app.add_routes(
            [
                web.post("/api/login", self.login),
                web.post("/api/logout", self.logout),
                web.get("/api/status", self.status),
                web.get("/api/events", self.events, allow_head=False),
                web.get("/api/oled", self.oled),
                web.get("/api/diagnostics", self.diagnostic),
                web.post("/api/mock", self.mock),
            ]
        )
        return app
