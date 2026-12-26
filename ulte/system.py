"""Linux host statistics shared by the Web console and ULTEPEU regular inform."""

import socket
import time
from pathlib import Path

PROC = Path("/proc")
NET = Path("/sys/class/net")


def uptime():
    try:
        return int((PROC / "uptime").read_text().split()[0].split(".")[0])
    except (OSError, ValueError, IndexError):
        return int(time.clock_gettime(time.CLOCK_BOOTTIME))


# Linux /proc/net/dev is scoped to the calling process's network namespace.
COUNTERS = {
    "rx_bytes": 0,
    "rx_packets": 1,
    "rx_errors": 2,
    "rx_dropped": 3,
    "rx_multicast": 7,
    "tx_bytes": 8,
    "tx_packets": 9,
    "tx_errors": 10,
    "tx_dropped": 11,
}


def iface_counters(iface):
    base = NET / iface
    out = {}
    try:
        # A process in a different network namespace can inherit the host's sysfs.
        if int((base / "ifindex").read_text()) == socket.if_nametoindex(iface):
            for name in COUNTERS:
                path = base / "statistics" / ("multicast" if name == "rx_multicast" else name)
                out[name] = int(path.read_text())
            return out
    except (OSError, ValueError):
        pass
    try:
        for line in (PROC / "net/dev").read_text().splitlines():
            device, _, counts = line.rpartition(":")
            if device.strip() == iface:
                values = counts.split()
                return {name: int(values[pos]) for name, pos in COUNTERS.items()}
    except (OSError, IndexError, ValueError):
        pass
    return out


def system_memory():
    metrics = {}
    try:
        for line in (PROC / "meminfo").read_text().splitlines():
            k, _, value = line.partition(":")
            if k in ("MemTotal", "MemAvailable", "MemFree", "Buffers"):
                metrics[k] = int(value.split()[0]) * 1024
    except (OSError, IndexError, ValueError):
        return {}
    out = {}
    available = metrics.get("MemAvailable", metrics.get("MemFree"))
    total = metrics.get("MemTotal")
    if total and available is not None and 0 <= available <= total:
        out.update(mem_total=total, mem_used=total - available)
    if "Buffers" in metrics:
        out["mem_buffer"] = metrics["Buffers"]
    return out


def cpu_ticks():
    try:
        with (PROC / "stat").open() as source:
            fields = source.readline().split()
        if len(fields) < 6 or fields[0] != "cpu":
            return None
        # guest and guest_nice are already included in user and nice.
        ticks = [int(v) for v in fields[1:9]]
        return sum(ticks), ticks[3] + ticks[4]
    except (OSError, ValueError):
        return None


class HostStats:
    """Cache for one second so connected browsers never reset the CPU interval."""

    def __init__(self, iface):
        self.iface = iface
        self._prev = None
        self._sampled = None
        self._metrics = {}

    def sample(self, seconds):
        now = time.monotonic()
        if self._sampled is None or now - self._sampled >= 1:
            self._sampled = now
            stats = system_memory()
            try:
                values = (PROC / "loadavg").read_text().split()
                for minutes, load in zip((1, 5, 15), values[:3], strict=False):
                    stats[f"loadavg_{minutes}"] = load
            except OSError:
                pass
            summary = {}
            if total := stats.get("mem_total"):
                summary["mem"] = f"{100 * stats['mem_used'] / total:.1f}"
            ticks = cpu_ticks()
            if ticks:
                # First sample uses the counters since boot. Later samples use deltas.
                total, idle = self._prev or (0, 0)
                dt, di = ticks[0] - total, ticks[1] - idle
                if dt > 0 and 0 <= di <= dt:
                    summary["cpu"] = f"{100 * (dt - di) / dt:.1f}"
                self._prev = ticks
            self._metrics = {
                "sys_stats": stats,
                "system-stats": summary,
                "interface": iface_counters(self.iface),
            }
        return {
            **self._metrics,
            "system-stats": {**self._metrics["system-stats"], "uptime": str(seconds)},
        }
