"""Foreground CLI. The single instance lock and all runtime data live outside the package."""

import argparse
import asyncio
import fcntl
import json
import os
import re
import signal
import subprocess
from contextlib import nullcontext
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from .agent import Agent
from .cellular.backend import Sim7600
from .discovery import Discovery
from .modem import MockModem
from .nethelper import Lan, read_lan
from .network import Network
from .oled import Panel, import_driver
from .store import ROOT, Journal, save
from .web import Console, reset_password

LOCAL = Lan("lo", "127.0.0.1", 8, "", "", 65536)


async def watch_lan(lan, runtime, console):
    while True:
        if lan != LOCAL:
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
                "url": "http://" + console.host,
                "modem": console.agent.radio.public(diagnostic=True),
                **{
                    k: snapshot[k]
                    for k in (
                        "standalone",
                        "device",
                        "controller",
                        "tunnel",
                        "discovery",
                        "statistics",
                        "lte_report",
                    )
                },
            },
        )
        await asyncio.sleep(5)


async def mock_ticks(modem):
    while True:
        await asyncio.sleep(1)
        modem.tick()


async def serve(
    lan, port, stop, journal, modem, *, standalone=False, remote=None, wwan=None, namespace=None
):
    runtime = ROOT / "run.json"
    panel = Panel(ROOT / "oled")
    state = ROOT / "sim7600" if isinstance(modem, Sim7600) else ROOT
    admin = ROOT / ("standalone" if lan == LOCAL else "lan-view") if standalone else state
    if not (admin / "admin.hash").exists():
        reset_password(admin)
    disabled = nullcontext(SimpleNamespace(status={"state": "disabled"}))
    async with (
        disabled
        if standalone
        else Network(lan.name, remote=remote, wwan=wwan, namespace=namespace, modem=modem) as network
    ):
        agent = Agent(lan, modem, network, journal, state, standalone=standalone)
        discovery = Discovery(agent)
        console = Console(agent, discovery, panel, admin, port)
        consoles = [console]
        if not standalone and isinstance(modem, Sim7600) and modem.control:
            consoles.append(Console(agent, discovery, panel, admin, port, loopback=True))
        runners = []
        tasks = []
        try:
            for view in consoles:
                runner = web.AppRunner(view.app(), access_log=None, shutdown_timeout=2)
                await runner.setup()
                runners.append(runner)
                await web.TCPSite(runner, view.bind, port).start()
            if not standalone:
                await discovery.open()
            for view in consoles:
                print(f"http://{view.host}", flush=True)
            journal.record(
                "Web", "独立模式 · UniFi 和 GRE 已关闭" if standalone else "局域网 HTTP 已启动"
            )
            journal.record("OLED", "素材就绪" if panel.ready else "请运行 import-oled")
            journal.record("LTE", agent.radio.source + " · " + (agent.radio.issue or agent.radio.scene))
            if not standalone:
                journal.record("GRE", "辅助进程就绪，等待配置")
                journal.record(
                    "UniFi", f"启动 ULTEPEU · {agent.firmware} · {lan.name} · {agent.radio.source}"
                )
                tasks.extend(
                    asyncio.create_task(coro)
                    for coro in (
                        agent.run(),
                        agent.maintenance(),
                        discovery.announce(),
                        network.wait(),
                    )
                )
            if isinstance(modem, Sim7600):
                tasks.append(asyncio.create_task(modem.monitor()))
            else:
                tasks.append(asyncio.create_task(mock_ticks(modem)))
            tasks.extend(
                (
                    asyncio.create_task(watch_lan(lan, runtime, console)),
                    asyncio.create_task(stop.wait()),
                )
            )
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            agent.unsubscribe()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if hasattr(discovery, "transport"):
                discovery.transport.close()
            for view in consoles:
                await view.stop_replay()
                view.sessions.clear()
            for runner in runners:
                await runner.cleanup()
            runtime.unlink(missing_ok=True)


async def run(args):
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    journal = Journal()
    if args.modem == "sim7600":
        modem = Sim7600(
            args.device,
            control=args.allow_control,
            managed_data=args.managed_data,
            signal_interval=args.signal_interval,
            usage_file=ROOT / "sim7600" / "usage.json",
        )
    else:
        modem = MockModem(period_file=ROOT / "mock-period")
    try:
        if isinstance(modem, Sim7600):
            await modem.refresh()
        interface = args.web_interface if args.standalone else args.interface
        lan = read_lan(interface) if interface else LOCAL
        while not stop.is_set():
            if lan:
                await serve(
                    lan,
                    args.web_port,
                    stop,
                    journal,
                    modem,
                    standalone=args.standalone,
                    remote=str(args.gre_remote) if args.gre_remote else None,
                    wwan=args.wwan_interface,
                    namespace=args.wwan_netns_pid,
                )
            if not stop.is_set():
                journal.record("LAN", "接口发生变化，等待重新绑定")
                await asyncio.sleep(3)
                try:
                    lan = read_lan(interface)
                except (ValueError, subprocess.SubprocessError):
                    lan = None
    finally:
        if isinstance(modem, Sim7600):
            await modem.close()
    journal.record("服务", "已停止，网络资源已回收")


async def probe(uid):
    modem = Sim7600(uid)
    try:
        state = await modem.refresh()
        print(json.dumps(state.public(diagnostic=True), ensure_ascii=False, indent=2))
        return state.model is not None
    finally:
        await modem.close()


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(prog="unifi-lte-plus")
    sub = cli.add_subparsers(dest="command", required=True)
    start = sub.add_parser("run", help="启动前台服务")
    mode = start.add_mutually_exclusive_group(required=True)
    mode.add_argument("--interface", help="有线管理接口，启用 UniFi 发现、inform 和 GRE 辅助进程")
    mode.add_argument("--standalone", action="store_true", help="不启动 UniFi 或 GRE，默认仅本机")
    start.add_argument("--web-interface", help="在指定局域网接口展示独立模式，禁用实机控制")
    start.add_argument("--modem", choices=["mock", "sim7600"], required=True)
    start.add_argument("--device", help="选定 ModemManager 的 Device 值，如 ulte-lab")
    start.add_argument(
        "--allow-control", action="store_true", help="仅在 127.0.0.1 开放所选 SIM7600 的一次性操作"
    )
    start.add_argument(
        "--signal-interval", type=int, default=0, help="按需开启详细信号采样，5–300 秒，默认不改动"
    )
    start.add_argument(
        "--managed-data",
        action="store_true",
        help="按 UniFi 配置连接并转发 GRE 到蜂窝 IPv4，可能产生流量费用",
    )
    start.add_argument(
        "--gre-remote", type=IPv4Address, help="GRE 外层对端。缺省使用有线网关，与 inform 地址分开"
    )
    start.add_argument("--wwan-interface", help="限定蜂窝出口，默认跟随已确认的 SIM7600 数据接口")
    start.add_argument("--wwan-netns-pid", type=int, help="可选，持有 WWAN 网络命名空间的进程 PID")
    start.add_argument("--web-port", type=int, default=8787)
    sub.add_parser("probe", help="只读查询 SIM7600 并输出脱敏状态").add_argument("--device")
    sub.add_parser("status", help="本机状态")
    reset = sub.add_parser(
        "reset-password", help="生成新密码并使已登录会话过期"
    ).add_mutually_exclusive_group()
    reset.add_argument("--standalone", action="store_true", help="仅本机独立模式")
    reset.add_argument("--lan-view", action="store_true", help="仅局域网独立模式")
    reset.add_argument("--sim7600", action="store_true", help="SIM7600 纳管模式")
    sub.add_parser("import-oled", help="导入本地原厂素材").add_argument("archive", type=Path)
    args = cli.parse_args()
    if args.command == "probe":
        if not asyncio.run(probe(args.device)):
            raise SystemExit(1)
        return
    ROOT.mkdir(mode=0o700, exist_ok=True)
    if args.command == "import-oled":
        idx = import_driver(args.archive, ROOT / "oled")
        print(f"已校验 {idx['sha256']} · 3 套字体 · 50 组屏幕槽位")
    elif args.command == "reset-password":
        reset_password(
            ROOT / "lan-view"
            if args.lan_view
            else ROOT / "standalone"
            if args.standalone
            else ROOT / "sim7600"
            if args.sim7600
            else ROOT
        )
    elif args.command == "status":
        with (ROOT / "run.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if (ROOT / "run.json").exists():
                    print(
                        json.dumps(
                            json.loads((ROOT / "run.json").read_text()), ensure_ascii=False, indent=2
                        )
                    )
                    return
            cli.error("服务未运行或尚未就绪")
    else:
        if os.geteuid() == 0:
            cli.error("请以普通用户启动主进程")
        if not 1 <= args.web_port <= 65535:
            cli.error("无效的 Web 端口")
        if any(
            v is not None and not v.strip() for v in (args.web_interface, args.interface, args.device)
        ):
            cli.error("接口和设备名不能为空")
        if args.modem == "mock" and (args.device or args.allow_control or args.signal_interval):
            cli.error("仅 SIM7600 支持设备选择、信号采样和硬件控制")
        if args.signal_interval and not 5 <= args.signal_interval <= 300:
            cli.error("信号采样间隔应为 5–300 秒")
        if args.web_interface and (not args.standalone or args.allow_control):
            cli.error("--web-interface 仅适用于不开放硬件控制的独立模式")
        if args.gre_remote and args.standalone:
            cli.error("--gre-remote 需要 --interface")
        if args.wwan_netns_pid is not None and (args.wwan_netns_pid <= 1 or not args.managed_data):
            cli.error("--wwan-netns-pid 需要有效 PID 和 --managed-data")
        if args.wwan_interface is not None and (
            not args.managed_data
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,14}", args.wwan_interface)
            or args.wwan_interface in (args.interface, "lo", "ulte-gre")
        ):
            cli.error("--wwan-interface 需要独立的蜂窝接口和 --managed-data")
        if args.managed_data and (args.modem != "sim7600" or args.standalone or not args.device):
            cli.error("--managed-data 需要 --interface、--modem sim7600 和 --device")
        if args.allow_control and not args.device:
            cli.error("硬件控制需要 --device")
        with (ROOT / "run.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                cli.error("服务已运行")
            (ROOT / "run.json").unlink(missing_ok=True)
            asyncio.run(run(args))
