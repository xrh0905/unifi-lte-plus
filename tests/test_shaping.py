"""Deterministic qdisc operations for kernels without sch_cake."""

import json
import unittest
from unittest.mock import patch

from ulte.nethelper import DEV, NFT
from ulte.shaping import TC, Shaper


class Shaping(unittest.TestCase):
    def setUp(self):
        self.devices = {"tx": ("wwan8", 3, 1420), "rx": (DEV, 4, 1476)}
        self.indices = {name: index for name, index, _ in self.devices.values()}
        self.shaper = Shaper("test", "ulte-" + "a" * 24, "wwan8", self.devices)
        self.queues = {}
        self.writes = []
        self.blocked = set()
        self.enterContext(patch("ulte.shaping.socket.if_nametoindex", self.indices.__getitem__))
        self.enterContext(patch("ulte.shaping.command", self.command))

    def command(self, program, *args, data=None):
        if program == NFT:
            raise OSError("nft unavailable")
        self.assertEqual(program, TC)
        dev = args[args.index("dev") + 1]
        if args[0] == "-j":
            return json.dumps([self.queues.get(dev, {"kind": "noqueue", "root": True, "handle": "0:"})])
        self.writes.append(args)
        op, handle = args[1], args[6]
        if op == "del":
            self.assertEqual(self.queues.pop(dev)["handle"], handle)
            return
        kind = args[7]
        if (dev, kind) in self.blocked:
            raise OSError("unsupported")
        self.assertEqual(op, "change" if dev in self.queues else "add")
        rate = int(args[9].removesuffix("kbit"))
        self.queues[dev] = {
            "kind": kind,
            "handle": handle,
            "root": True,
            "options": {args[8]: rate * 125},
        }

    def test_cake_readback_drift_and_cleanup(self):
        policy = {"tx": 128, "rx": 1024}
        initial = self.shaper.apply(policy)
        self.assertEqual(initial["tx"]["algorithm"], "cake")
        self.assertFalse(initial["rx"]["degraded"])
        self.assertEqual(initial, self.shaper.apply(policy))
        self.assertEqual(len(self.writes), 2)
        self.queues[DEV]["options"]["bandwidth"] = 1
        self.assertEqual(initial, self.shaper.apply(policy))
        self.assertEqual(self.queues[DEV]["options"]["bandwidth"], 1024 * 125)
        self.assertEqual(self.shaper.apply({"tx": 256})["tx"]["rate"], 256)
        self.assertNotIn(DEV, self.queues)
        self.assertEqual(self.shaper.apply({}), {})
        self.assertFalse(self.queues)

    def test_mixed_and_retry_on_change(self):
        self.blocked.add(("wwan8", "cake"))
        initial = self.shaper.apply({"tx": 128, "rx": 512})
        self.assertEqual(initial["tx"]["reason"], "cake_unavailable")
        self.assertEqual(initial["tx"]["algorithm"], "tbf")
        self.assertEqual(initial["rx"]["algorithm"], "cake")
        self.blocked.clear()
        self.assertEqual(self.shaper.apply({"tx": 256, "rx": 512})["tx"]["algorithm"], "cake")
        self.queues[DEV]["handle"] = "abcd:"
        self.indices["wwan8"] += 1
        self.shaper.clear()
        self.assertEqual(len(self.queues), 2)

    def test_partial_failure_restores_previous_and_retries(self):
        self.blocked.update(((DEV, "cake"), (DEV, "tbf")))
        self.shaper.apply({"tx": 128})
        result = self.shaper.apply({"tx": 512, "rx": 128})
        self.assertEqual(result["error"], "shaping_failed")
        self.assertEqual(self.queues["wwan8"]["options"]["bandwidth"], 128 * 125)
        self.assertNotIn(DEV, self.queues)
        self.blocked.clear()
        self.assertEqual(self.shaper.apply({"tx": 512, "rx": 128})["rx"]["algorithm"], "cake")

    def test_reject_bad_rates(self):
        for bad in (-1, "128", True, 2**31, 1.5):
            self.assertEqual(self.shaper.apply({"tx": bad})["error"], "invalid_rate")
        self.assertFalse(self.writes)
