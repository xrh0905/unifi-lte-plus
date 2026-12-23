import socket
import tempfile
from pathlib import Path

from aiohttp import web

from ulte.agent import Agent
from ulte.auth import hash_password
from ulte.discovery import Discovery
from ulte.modem import MockModem
from ulte.nethelper import Lan
from ulte.oled import Panel
from ulte.store import Journal, atomic
from ulte.web import Console

MAC = "02:11:22:33:44:55"
LAN = Lan("lo", "127.0.0.1", 8, "127.0.0.2", MAC, 1500)
TEST_PASSWORD = "mock-only-passphrase"


class FakeNetwork:
    def __init__(self):
        self.status = {"state": "waiting"}
        self.tunnel = None

    async def apply(self, t):
        self.tunnel = t
        self.status = {"state": "up" if t else "waiting"}
        return self.status


def agent(directory, modem=None, lan=LAN):
    return Agent(
        lan,
        MockModem() if modem is None else modem,
        FakeNetwork(),
        Journal(),
        directory,
        resolve=lambda lan: [(lan.gateway, "test")],
    )


class Lab:
    def __init__(self, modem=None, lan=LAN):
        self.modem, self.lan = modem, lan

    async def __aenter__(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.root = Path(self.scratch.name)
        atomic(self.root / "admin.hash", hash_password(TEST_PASSWORD, 1000).encode())
        self.agent = agent(self.root, self.modem, self.lan)
        sock = socket.socket()
        sock.bind((self.lan.ip, 0))
        port = sock.getsockname()[1]
        self.url = f"http://{self.lan.ip}:{port}"
        self.console = Console(
            self.agent, Discovery(self.agent), Panel(Path(".local/oled")), self.root, port
        )
        self.runner = web.AppRunner(self.console.app(), shutdown_timeout=0.2, access_log=None)
        await self.runner.setup()
        await web.SockSite(self.runner, sock).start()
        return self

    async def __aexit__(self, *args):
        self.agent.unsubscribe()
        self.console.sessions.clear()
        await self.console.stop_replay()
        await self.runner.cleanup()
        self.scratch.cleanup()
