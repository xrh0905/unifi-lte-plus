"""Parent end of a single private, bounded network-helper channel."""

import asyncio
import json
import os
import socket
import subprocess
from dataclasses import asdict
from pathlib import Path

from . import nethelper


class Network:
    def __init__(self, name):
        self.name = name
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
            str(Path(nethelper.__file__).resolve()),
            self.name,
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

    async def apply(self, tunnel):
        data = asdict(tunnel) if tunnel else None
        self.writer.write(json.dumps(data).encode() + b"\n")
        await self.writer.drain()
        self.status = await self._response()
        return self.status

    async def __aexit__(self, *exc):
        self.writer.close()
        await self.writer.wait_closed()
        if await self.process.wait() and exc[0] is None:
            raise subprocess.SubprocessError("network helper exited abnormally")
