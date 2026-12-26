"""Type contracts of mcad's two host statistics objects and per-interface counters."""

import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ulte import system

from .lab import agent


class HostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(system, "PROC", self.root))
        self.enterContext(patch.object(system, "NET", self.root / "devices"))
        (self.root / "net").mkdir()
        (self.root / "meminfo").write_text(
            "MemTotal: 2000 kB\nMemFree: 15 kB\nMemAvailable: 750 kB\nBuffers: 20 kB\n"
        )
        (self.root / "loadavg").write_text("0.11 2.33 4.50 1/32 101\n")
        (self.root / "stat").write_text("cpu  10 5 20 55 5 3 1 1 5 3\ncpu0 10 5 20 55\n")
        (self.root / "uptime").write_text("1000.94 1270.01\n")
        (self.root / "net/dev").write_text("  lo: 10001 19 2 3 4 5 6 7 20012 29 20 30 40 50 60 70\n")

    def test_regular_inform_and_event(self):
        a = agent(self.root)
        url = "http://test:8080/inform"
        data = a.payload.build(a, url)
        self.assertEqual(data["uptime"], 1000)
        self.assertLess(a.service_uptime, 1000)
        self.assertEqual(
            data["sys_stats"],
            {
                "mem_total": 2000 * 1024,
                "mem_used": 1250 * 1024,
                "mem_buffer": 20 * 1024,
                "loadavg_1": "0.11",
                "loadavg_5": "2.33",
                "loadavg_15": "4.50",
            },
        )
        self.assertEqual(data["system-stats"], {"cpu": "40.0", "mem": "62.5", "uptime": "1000"})
        self.assertEqual(data["stats_inform_interval"], (data["time_ms"] + 999) // 1000)
        self.assertIs(type(data["time_ms"]), int)
        for table in ("if_table", "port_table"):
            entry = data[table][0]
            for field, value in zip(
                system.COUNTERS, (10001, 19, 2, 3, 7, 20012, 29, 20, 30), strict=True
            ):
                self.assertEqual(entry[field], value)
                self.assertIs(type(entry[field]), int)
        notice = a.payload.build(a, url, {"event": "EVENT_CONNECTED"})
        for field in (
            "sys_stats",
            "system-stats",
            "if_table",
            "port_table",
            "time_ms",
            "stats_inform_interval",
        ):
            self.assertNotIn(field, notice)
        self.assertEqual(notice["uptime"], 1000)

    def test_cpu_sampling_is_independent_of_browser_polling_rate(self):
        sampler = system.HostStats("lo")
        with patch("ulte.system.time.monotonic", side_effect=[1, 1.99, 2, 3, 4]):
            self.assertEqual(sampler.sample(1)["system-stats"]["cpu"], "40.0")
            (self.root / "stat").write_text("cpu 11 5 20 64 5 3 1 1 99 500\n")
            self.assertEqual(sampler.sample(2)["system-stats"]["cpu"], "40.0")
            self.assertEqual(sampler.sample(2)["system-stats"]["cpu"], "10.0")
            self.assertNotIn("cpu", sampler.sample(3)["system-stats"])
            (self.root / "stat").write_text("cpu 1 1 1 1 1\n")
            self.assertNotIn("cpu", sampler.sample(4)["system-stats"])

    def test_sysfs_multicast_and_namespace_fallback(self):
        base = system.NET / "lo"
        (base / "statistics").mkdir(parents=True)
        (base / "ifindex").write_text(str(socket.if_nametoindex("lo")))
        for name in system.COUNTERS:
            (base / "statistics" / ("multicast" if name == "rx_multicast" else name)).write_text(
                "9223372036854775810\n"
            )
        self.assertEqual(system.iface_counters("lo"), dict.fromkeys(system.COUNTERS, 2**63 + 2))
        (base / "ifindex").write_text("-1")
        self.assertEqual(system.iface_counters("lo")["rx_multicast"], 7)
        self.assertEqual(system.iface_counters("invalid0"), {})

    def test_memory_fallback_and_unavailable_fields(self):
        (self.root / "meminfo").write_text("MemTotal: 4000 kB\nMemFree: 1000 kB")
        self.assertEqual(system.system_memory(), {"mem_total": 4096000, "mem_used": 3072000})
        for name in ("stat", "meminfo", "uptime", "loadavg"):
            (self.root / name).unlink()
        self.assertIsInstance(system.uptime(), int)
        info = system.HostStats("lo").sample(876)
        self.assertEqual(info["sys_stats"], {})
        self.assertEqual(info["system-stats"], {"uptime": "876"})
