"""Private network-helper channels. One worker per network namespace."""

import asyncio
import json
import os
import secrets
import socket
import subprocess
from contextlib import AsyncExitStack
from dataclasses import asdict
from pathlib import Path

from . import nethelper


class Helper:
    def __init__(self, script, args, namespace=None):
        self.script = Path(nethelper.__file__).resolve().with_name(script)
        self.args = args
        self.namespace = namespace
        self.status = {"state": "waiting"}
        self.process = None

    async def __aenter__(self):
        owner, child = socket.socketpair()
        sudo_file = os.environ.get("ULTE_SUDO_FILE")
        # Only sudo consumes the descriptor. No password goes into env, args, the application or its logs.
        cmd = [
            "/usr/bin/sudo",
            *(["-Skp", ""] if sudo_file else ["-n"]),
            "--",
            *(
                ["/usr/bin/nsenter", "--target", str(self.namespace), "--net", "--"]
                if self.namespace
                else []
            ),
            "/usr/bin/setpriv",
            "--reuid",
            str(os.getuid()),
            "--regid",
            str(os.getgid()),
            "--clear-groups",
            "--bounding-set=-all,+net_admin",
            "--inh-caps=+net_admin",
            "--ambient-caps=+net_admin",
            "--no-new-privs",
            "/usr/bin/python3",
            "-I",
            "-S",
            str(self.script),
            *self.args,
        ]
        try:
            with (
                child,
                await asyncio.to_thread(open, sudo_file or os.devnull, "rb", buffering=0) as stdin,
            ):
                self.process = await asyncio.create_subprocess_exec(
                    *cmd, stdin=stdin, stdout=child, start_new_session=bool(sudo_file)
                )
            self.reader, self.writer = await asyncio.open_connection(sock=owner, limit=2048)
            self.status = await self._response()
        except BaseException:
            owner.close()
            if self.process:
                await self.process.wait()
            raise
        return self

    async def _response(self):
        try:
            line = await asyncio.wait_for(self.reader.readline(), 20)
        except TimeoutError as exc:
            raise RuntimeError("GRE helper timed out") from exc
        if not line:
            raise RuntimeError("GRE helper stopped. Check sudo authorization and interface.")
        return json.loads(line)

    async def request(self, data):
        self.writer.write(json.dumps(data).encode() + b"\n")
        await self.writer.drain()
        self.status = await self._response()
        return self.status

    async def __aexit__(self, *exc):
        self.writer.close()
        await self.writer.wait_closed()
        if await self.process.wait() and exc[0] is None:
            raise subprocess.SubprocessError("network helper exited abnormally")


class Network:
    def __init__(self, name, *, remote=None, wwan=None, namespace=None, modem=None):
        self.name = name
        self.wwan, self.modem = wwan, modem
        self.status = {"state": "waiting"}
        self._stack = AsyncExitStack()
        self._configured = None
        self._outer = {}
        args = [name, remote or "-"]
        self.inner = None
        if wwan or getattr(modem, "managed_data", False):
            token = "ulte-" + secrets.token_hex(12)
            self.inner = Helper("forward.py", [wwan or "-", token], namespace)
            args.extend(["0", token])
        self.lan = Helper("nethelper.py", args)

    async def __aenter__(self):
        try:
            if self.inner:
                await self._stack.enter_async_context(self.inner)
                if self.inner.namespace:
                    # iproute2 opens /proc/PID/ns/net as the unprivileged helper.
                    # Target the worker of the same UID, not the root namespace owner.
                    self.lan.args[2] = str(self.inner.status["pid"])
            await self._stack.enter_async_context(self.lan)
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc):
        return await self._stack.__aexit__(*exc)

    async def wait(self):
        tasks = [asyncio.create_task(h.process.wait()) for h in (self.lan, self.inner) if h]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            raise RuntimeError("GRE helper stopped")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def apply(self, tunnel, *, shaping=None):
        data = asdict(tunnel) if tunnel else None
        if not self.inner:
            self.status = await self.lan.request(data)
        else:
            self.status = await self._forward(data, shaping or {})
        return self.status

    async def check_connectivity(self):
        """Run in the WWAN namespace only while the verified bearer still owns the route."""
        if not self.inner or not self._configured or self.status.get("state") != "up":
            return None
        _, uplink, generation = self._configured

        def valid():
            s = self.modem.read()
            return (
                s.generation == generation
                and s.connected
                and s.owned
                and s.bearer
                and s.interface == uplink["interface"]
                and s.ip == uplink["ip"]
            )

        if not valid():
            return None
        result = await self.inner.request({"check": True})
        return result.get("reachable") if valid() else None

    async def _forward(self, data, shaping):
        s = self.modem.read()
        ready = s.source == "sim7600" and s.connected and s.bearer and s.owned and s.interface and s.ip
        if not data or not ready:
            self._configured = None
            await self.inner.request(None)
            return {
                "state": "waiting",
                "mode": "forward",
                "reason": "session" if data else "configuration",
            }
        if s.interface == self.name or (self.wwan and s.interface != self.wwan):
            self._configured = None
            await self.inner.request(None)
            return {"state": "error", "mode": "forward", "error": "wrong_wwan"}
        uplink = {
            "interface": s.interface,
            "ip": s.ip,
            "gateway": s.gateway,
            "dns": s.dns[0] if s.dns else None,
        }
        key = (data, uplink, s.generation)
        if self._configured != key:
            self._configured = None
            await self.inner.request(None)
            reply = await self.lan.request(data)
            if reply["state"] != "ready":
                return reply
            self._outer = reply
        status = await self.inner.request(
            {**data, "uplink": uplink, "mtu": self._outer["mtu"], "shaping": shaping}
        )
        if status["state"] != "up":
            self._configured = None
            return status
        self._configured = key
        return {**self._outer, **status}
