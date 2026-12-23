"""ULTEPEU inform. Structural fields and Linux counters adapted from uhg."""

import time
from pathlib import Path

from . import HOST, MODEL


def iface_counters(iface: str) -> dict[str, int]:
    base = Path(f"/sys/class/net/{iface}/statistics")
    out = {}
    for k in (
        "rx_bytes",
        "tx_bytes",
        "rx_packets",
        "tx_packets",
        "rx_errors",
        "tx_errors",
        "rx_dropped",
        "tx_dropped",
    ):
        try:
            out[k] = int((base / k).read_text())
        except (OSError, ValueError):
            out[k] = 0
    return out


def loadavg() -> tuple[str, str, str]:
    try:
        a = Path("/proc/loadavg").read_text().split()
        return a[0], a[1], a[2]
    except OSError:
        return "0", "0", "0"


def meminfo() -> tuple[int, int]:
    """(total_bytes, used_bytes)"""
    vals = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            vals[k] = int(v.split()[0]) * 1024
    except OSError:
        return 0, 0
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    return total, total - avail


def cpu_percent_sample(prev: list[int] | None) -> tuple[float, list[int]]:
    try:
        f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except OSError:
        return 0.0, prev or []
    if not prev:
        return 0.0, f
    idle = (f[3] + f[4]) - (prev[3] + prev[4])
    total = sum(f) - sum(prev)
    return (100.0 * (total - idle) / total if total > 0 else 0.0), f


def lte_fields(s):
    radio = "suspended" if s.scene == "quota" else ("home" if s.registered else "searching")
    status = {
        "standby": "ready",
        "weak": "ready",
        "recovered": "ready",
        "usage": "ready",
        "unreachable": "ready",
        "limited": "ready",
        "quota": "data_limit",
    }.get(s.scene, s.scene)
    fields = {
        "lte_state": status,
        "lte_connected": "yes" if s.connected else "no",
        "lte_radio": radio,
        "lte_pdptype": "IPV4",
        "lte_failover": False,
        "lte_enabled": "true",
        "sim_pin_lock": s.sim in ("pin", "puk"),
        "sim_pin_verified": s.sim == "ready",
        "lte_rxbytes": str(s.rx),
        "lte_txbytes": str(s.tx),
    }
    if s.imei:
        fields["lte_imei"] = s.imei
    if s.iccid:
        fields.update(
            lte_iccid=s.iccid,
            lte_sim_mcc="001",
            lte_sim_mnc="01",
            lte_sim_spn="Mock LTE",
            lte_sim_incompatible=False,
            lte_is_sim_pin_required=s.sim in ("pin", "puk"),
            lte_is_sim_pin_verified=s.sim == "ready",
        )
    if s.retries is not None:
        fields["sim_pin_tries_remaining"] = s.retries
        fields["lte_sim_pin_tries_left"] = s.retries if s.sim == "pin" else 0
    if s.registered:
        fields.update(
            lte_mode="LTE",
            lte_rat="LTE",
            lte_radio_mode="LTE",
            lte_networkoperator=s.operator,
            lte_signal=str(s.bars),
            lte_rsrp=str(s.rsrp),
            lte_rsrq=str(s.rsrq),
            lte_rssi=str(s.rssi),
            lte_sinr=str(s.sinr),
            lte_band="3",
        )
    if s.ip:
        fields["lte_ip"] = s.ip
    return fields


class Payload:
    def __init__(self):
        self.prev = None

    def build(self, agent, url):
        lan, mac = agent.lan, agent.mac
        stats = iface_counters(lan.name)
        total, used = meminfo()
        cpu, self.prev = cpu_percent_sample(self.prev)
        loads = loadavg()
        mask = str(lan.network.netmask)
        return {
            "model": MODEL,
            "model_display": "U-LTE Pro",
            "version": agent.firmware,
            "board_rev": 11,
            "serial": mac.replace(":", "").upper(),
            "mac": mac,
            "hostname": HOST,
            "default": not agent.adopted,
            "inform_url": url,
            "time": int(time.time()),
            # Old snapshots only contain tunnel keys. Request a complete configuration once on migration.
            "cfgversion": agent.state.get("applied", "?") if "settings" in agent.state else "?",
            "ip": lan.ip,
            # This agent is an L3 inform endpoint. The port's physical subnet remains in if_table.
            "netmask": "255.255.255.255",
            "gateway_ip": lan.gateway,
            "state": 1,
            "uptime": agent.uptime,
            "isolated": False,
            "locating": agent.locating,
            "if_table": [
                {"name": "br0", "mac": mac, "ip": lan.ip, "netmask": mask, "up": True, **stats}
            ],
            "port_table": [
                {
                    "port_idx": 1,
                    "name": "Port 1",
                    "media": "GE",
                    "up": True,
                    "is_uplink": True,
                    "enable": True,
                    **stats,
                }
            ],
            "sys_stats": {
                "loadavg_1": loads[0],
                "loadavg_5": loads[1],
                "loadavg_15": loads[2],
                "mem_total": total,
                "mem_used": used,
            },
            "system-stats": {
                "cpu": f"{cpu:.1f}",
                "mem": f"{100 * used / total if total else 0:.1f}",
                "uptime": str(agent.uptime),
            },
            **lte_fields(agent.modem.read()),
        }
