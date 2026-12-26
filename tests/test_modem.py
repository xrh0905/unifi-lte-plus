import tempfile
import unittest
from pathlib import Path

from ulte.modem import SCENES, MockModem
from ulte.oled import FONTS, Panel
from ulte.payload import lte_fields


class ModemTests(unittest.TestCase):
    def test_scenes(self):
        m = MockModem(lambda: 123)
        events = []
        stop = m.subscribe(events.append)
        for name in SCENES:
            m.command("scene", name, name)
            state = m.read()
            self.assertEqual(state.timestamp, 123)
            self.assertEqual(state, events[-1])
            fields = lte_fields(state)
            if not state.registered:
                self.assertIsNone(state.bars)
                self.assertNotIn("lte_rssi", fields)
            if state.sim == "unknown":
                self.assertEqual(fields, {})
            else:
                self.assertEqual(fields["lte_connected"] == "yes", state.connected)
                self.assertEqual(fields["lte_pdptype"], "IPV4")
            self.assertNotIn("lte_failover", fields)
            self.assertEqual("lte_imei" in fields, state.sim != "unknown")
            self.assertEqual("lte_iccid" in fields, state.sim not in ("unknown", "absent"))
        stop()
        self.assertTrue(m.read().connected)
        total = m.read().rx + m.read().tx
        m.command("add_usage", "", "more")
        self.assertEqual(m.read().rx + m.read().tx, total + 100 * 1024**2)
        self.assertEqual(len(events), len(SCENES))

    def test_idempotent_and_timeout(self):
        m = MockModem()
        m.command("scene", "pin", "start")
        for idx in ("a", "b", "c"):
            first = m.command("wrong_pin", "", idx)
            self.assertIs(m.command("wrong_pin", "", idx), first)
        self.assertEqual(m.read().sim, "puk")
        before = m.read()
        self.assertEqual(m.command("timeout", "", "t").outcome, "timeout")
        self.assertEqual(m.read(), before)
        with self.assertRaises(ValueError):
            m.command("wrong_pin", "", "d")

    def test_synthetic_oled(self):
        with tempfile.TemporaryDirectory() as tmp:
            panel = Panel(Path(tmp))
        m = MockModem()
        self.assertIsNone(panel.render(m.read()))
        panel.fonts = [bytes(8 * n) for _, n, _ in FONTS]
        panel.screens = bytes([255]) * 102400
        self.assertEqual(panel.render(m.read(), locating=True), (0, bytes([255]) * 640 + bytes(384)))
        self.assertEqual(panel.render(m.read(), locating=True, locate_phase=1), (0, bytes(1024)))
        self.assertEqual(panel.render(m.read(), configured=False, phase=0)[0], 27)
        self.assertEqual(panel.render(m.read(), configured=False, phase=5)[0], 28)
        self.assertEqual(panel.render(m.read(), first_config_age=0)[0], 41)

    @unittest.skipUnless(Path(".local/oled/index.json").exists(), "local OEM import not present")
    def test_local_panel(self):
        panel = Panel(Path(".local/oled"))
        self.assertTrue(panel.ready)
        m = MockModem(lambda: 0)
        pages = []
        for scene in SCENES:
            m.command("scene", scene, scene)
            _page, pixels = panel.render(m.read())
            pages.append(pixels)
            self.assertEqual(len(pixels), 1024)
            self.assertGreater(sum(x.bit_count() for x in pixels), 25)
            self.assertLess(sum(x.bit_count() for x in pixels), 3500)
        self.assertEqual(len(set(pages[2:5])), 3)
        counts = []
        for n in range(6):
            m.command("signal", str(n), str(n))
            raw = panel.render(m.read(), phase=10)[1]
            counts.append(sum(b.bit_count() for b in raw))
        self.assertEqual(sorted(set(counts)), counts)
        self.assertEqual(panel.render(m.read(), phase=5)[0], 9)
