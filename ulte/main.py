"""Foreground CLI. The single instance lock and all runtime data live outside the package."""

import argparse
import asyncio
import fcntl
import json
import os
import signal
import subprocess
from pathlib import Path

from aiohttp import web

from .agent import Agent
from .discovery import Discovery
from .modem import SCENES, MockModem
from .nethelper import read_lan
from .network import Network
from .oled import Panel, import_driver
from .store import ROOT, Journal, save
from .web import Console, reset_password, tls


async def watch_lan(lan, runtime, console):
    while True:
        try:
            current = await asyncio.to_thread(read_lan, lan.name)
        except (OSError, ValueError, subprocess.SubprocessError):
            return
        if current != lan:
            return
        snapshot = console.snapshot()
        save(
            runtime,
            {
                "pid": os.getpid(),
                "url": "https://" + console.host,
                **{k: snapshot[k] for k in ("device", "controller", "tunnel", "discovery")},
            },
        )
        await asyncio.sleep(5)


async def serve(lan, port, stop, journal, modem):
    runtime = ROOT / "run.json"
    ssl, fp = tls(ROOT, lan.ip)
    panel = Panel(ROOT / "oled")
    async with Network(lan.name) as network:
        agent = Agent(lan, modem, network, journal, ROOT)
        discovery = Discovery(agent)
        console = Console(agent, discovery, panel, ROOT, port)
        runner = web.AppRunner(console.app(), access_log=None, shutdown_timeout=2)

        def changed(s):
            journal.record("Mock", SCENES[s.scene] + " · " + modem.last.outcome)
            agent.wake.set()

        remove = modem.subscribe(changed)
        await runner.setup()
        tasks = []
        try:
            await web.TCPSite(runner, lan.ip, port, ssl_context=ssl).start()
            await discovery.open()
            print(f"https://{console.host} · TLS SHA-256 {fp}", flush=True)
            journal.record("Web", "局域网 HTTPS 已启动")
            journal.record("OLED", "素材就绪" if panel.ready else "请运行 import-oled")
            journal.record("GRE", "辅助进程就绪，等待配置")
            journal.record("UniFi", f"启动 ULTEPEU · {agent.firmware} · {lan.name} · Mock")
            tasks = [
                asyncio.create_task(coro)
                for coro in (
                    agent.run(),
                    agent.maintenance(),
                    discovery.announce(),
                    watch_lan(lan, runtime, console),
                    network.process.wait(),
                    stop.wait(),
                )
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            remove()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if hasattr(discovery, "transport"):
                discovery.transport.close()
            await console.stop_replay()
            console.sessions.clear()
            await runner.cleanup()
            runtime.unlink(missing_ok=True)


async def run(args):
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    journal = Journal()
    if not (ROOT / "admin.hash").exists():
        reset_password(ROOT)
    modem = MockModem()
    lan = read_lan(args.interface)
    while not stop.is_set():
        if lan:
            await serve(lan, args.web_port, stop, journal, modem)
        if not stop.is_set():
            journal.record("LAN", "接口发生变化，等待重新绑定")
            await asyncio.sleep(3)
            try:
                lan = read_lan(args.interface)
            except (ValueError, subprocess.SubprocessError):
                lan = None
    journal.record("服务", "已停止，网络资源已回收")


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(prog="unifi-lte-plus")
    sub = cli.add_subparsers(dest="command", required=True)
    start = sub.add_parser("run", help="启动前台服务")
    start.add_argument("--interface", required=True)
    start.add_argument("--modem", choices=["mock"], required=True)
    start.add_argument("--web-port", type=int, default=8787)
    sub.add_parser("status", help="本机状态")
    sub.add_parser("reset-password", help="生成新密码并使已登录会话过期")
    sub.add_parser("import-oled", help="导入本地原厂素材").add_argument("archive", type=Path)
    args = cli.parse_args()
    ROOT.mkdir(mode=0o700, exist_ok=True)
    if args.command == "import-oled":
        idx = import_driver(args.archive, ROOT / "oled")
        print(f"已校验 {idx['sha256']} · 3 套字体 · 50 组屏幕槽位")
    elif args.command == "reset-password":
        reset_password(ROOT)
    elif args.command == "status":
        if not (ROOT / "run.json").exists():
            cli.error("服务未运行")
        print(json.dumps(json.loads((ROOT / "run.json").read_text()), ensure_ascii=False, indent=2))
    else:
        if os.geteuid() == 0:
            cli.error("请以普通用户启动主进程")
        with (ROOT / "run.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                cli.error("服务已运行")
            asyncio.run(run(args))
