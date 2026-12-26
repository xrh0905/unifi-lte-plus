"""Static, digest-pinned 7.0.110 import. No kernel module or firmware execution."""

import hashlib
import json
import tarfile
from datetime import date, datetime
from pathlib import Path

import zstandard

from .firmware import state as firmware_state
from .store import atomic, save

DRIVER = "u-lte-emu/rootfs/lib/modules/4.4.153/ssd1317fb-spi.ko"
SHA = "2e6fb8b4301a7b825975580aba04118e2f3c3b67204f374966c4ff3e5cf53f09"
# Big endian MIPS ELF .data file offset and section-relative offsets for this digest only.
DATA, SCREENS = 0x7DE0, 0x1570
FONTS = [(0x970, 256, 6), (0x170, 256, 5), (0x1170, 128, 8)]


def import_driver(archive: Path, destination: Path):
    with (
        archive.open("rb") as src,
        zstandard.ZstdDecompressor().stream_reader(src) as stream,
        tarfile.open(mode="r|", fileobj=stream) as tar,
    ):
        for item in tar:
            if item.name != DRIVER:
                continue
            if not item.isfile() or item.size != 154128:
                raise ValueError("unexpected driver file")
            raw = tar.extractfile(item).read()
            break
        else:
            raise ValueError("driver missing")
    if hashlib.sha256(raw).hexdigest() != SHA:
        raise ValueError("wrong OLED driver hash")
    parts = {
        f"font{i}.bin": raw[DATA + off : DATA + off + count * 8]
        for i, (off, count, _) in enumerate(FONTS)
    }
    # The driver's %s handler selects 2*id + (orientation & 1) and inverts the bytes.
    table = raw[DATA + SCREENS : DATA + SCREENS + 100 * 1024]
    parts["screens.bin"] = bytes(b ^ 255 for b in table)
    index = {
        "sha256": SHA,
        "driver": DRIVER,
        "orientation": 3,
        "bit_order": "lsb-left",
        "fonts": [{"id": i, "width": w, "height": 8, "count": n} for i, (_, n, w) in enumerate(FONTS)],
        "screens": [
            {
                "id": i,
                "landscape": i * 2048,
                "portrait": i * 2048 + 1024,
                "blank_slot": not any(table[i * 2048 + 1024 : i * 2048 + 2048]),
            }
            for i in range(50)
        ],
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in parts.items()},
    }
    for name, data in parts.items():
        atomic(destination / name, data)
    save(destination / "index.json", index)
    return index


def usage_text(total):
    """ultedisplayd 0x401b1a. This formatter differs from the alert shell script."""
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(total)
    idx = 0
    if total >= 1024:
        while value + 0.5 > 999 and idx < len(units) - 1:
            value /= 1024
            idx += 1
    h = int(value * 100 + 0.5)
    precision = 0 if h % 100 == 0 or h >= 10000 else 1 if h % 10 == 0 or h >= 1000 else 2
    number = f"{h / 100:.{precision}f}"
    unit = units[idx]
    return number + (" " if len(number) + len(unit) < 7 else "") + unit


def date_text(s):
    if not (s.usage_period and s.cycle_start):
        return None
    try:
        start = date.fromisoformat(s.cycle_start)
        end = datetime.fromtimestamp(s.timestamp).date()
    except (OSError, TypeError, ValueError, OverflowError):
        return None
    if end < start:
        return None
    return f"{start.month}/{start.day}-{end.month}/{end.day}"


def signal_bars(point, page, count):
    """ssd1317fb-spi %u. The large glyph preserves the outline of unlit bars."""
    big = page in (3, 7, 46)
    for i in range(5):
        if big:
            left = (9 if page == 7 else 8) + i * 10
            height = 10 + i * 6
            for dy in range(height):
                edge = min(dy, height - 1 - dy)
                inset = 2 if edge == 0 else 1 if edge == 1 else 0
                for dx in range(7):
                    lit = inset <= dx <= 6 - inset and (
                        i < count or edge == 0 or dx in (inset, 6 - inset)
                    )
                    point(left + dx, 71 - dy, lit)
        else:
            bottom = 53 if page in (5, 9) else 46
            for dy in range(4 + 2 * i):
                for dx in range(2):
                    point(25 + 3 * i + dx, bottom - dy, i < count)


class DisplayClock:
    """One physical display shared by all clients. Only elapsed time advances the program."""

    def __init__(self):
        self.command = None
        self.since = self.tick = 0
        self.ready = self.limit = 0
        self.last = None

    def step(self, command, now, days):
        if self.command != command:
            self.command, self.since, self.tick = command, now, -1
        elapsed = max(0, now - self.since)
        ticks = int(elapsed) - self.tick
        self.tick = int(elapsed)
        if command == "ready":
            # Both firmware counters increment before selection and survive other branches.
            if days:
                self.ready = (self.ready + ticks) % 15
                return self.ready
            # Map 0..4,10..14 to two contiguous pages. Missing dates skip 5..9.
            idx = min(self.ready, 5) if self.ready < 10 else self.ready - 5
            if 5 <= self.ready < 10 and ticks:
                ticks -= 1
            idx = (idx + ticks) % 10
            self.ready = idx + 5 if idx >= 5 else idx
            return idx
        if command == "data_limit":
            self.limit = (self.limit + ticks) % 10
            return self.limit
        if command == "pending":
            # The driver waits for the first %g before writing either adoption page.
            return elapsed - 5
        return elapsed


class Panel:
    def __init__(self, directory):
        self.clock = DisplayClock()
        self.screens = b""
        self.fonts = []
        try:
            idx = json.loads((directory / "index.json").read_text())
            if idx["sha256"] != SHA:
                return

            def read(name, size):
                data = (directory / name).read_bytes()
                if len(data) != size or hashlib.sha256(data).hexdigest() != idx["files"][name]:
                    raise ValueError("asset integrity")
                return data

            self.fonts = [read(f"font{i}.bin", n * 8) for i, (_, n, _) in enumerate(FONTS)]
            self.screens = read("screens.bin", 102400)
        except (KeyError, OSError, ValueError, TypeError):
            pass

    @property
    def ready(self):
        return bool(self.screens)

    def render(
        self,
        state,
        *,
        phase=0,
        now=None,
        locating=False,
        locate_phase=0,
        configured=True,
        lan_ready=True,
        lan_ip="",
        mac="",
        first_config_age=None,
    ):
        if not self.ready:
            return None
        status = firmware_state(state)
        days = date_text(state)
        message = None
        if locating:
            command = "locating"
        elif state.sim == "absent":
            message = 7, " INSERT ", " SIM CARD"
        elif state.sim_incompatible:
            message = 9, " CHECK ", " SIM CARD"
        elif state.sim == "puk":
            message = 2, " PUK CODE", " REQUIRED"
        elif configured and (state.sim == "pin" or (state.pin_lock and state.pin_verified is False)):
            message = 2, " PIN CODE", " REQUIRED"
        elif not lan_ready:
            command = "obtaining_ip"
        elif first_config_age is not None and 0 <= first_config_age < 1:
            command = "first_config"
        elif not configured:
            command = "pending"
        else:
            command = status
        if message:
            command = "sim_message"
        if now is not None:
            phase = self.clock.step(command, now, days)
            if command == "modem_init" or phase < 0:
                return self.clock.last or (0, self.screens[1024:2048])

        animation = max(0, int(phase * 4) - 1) % 4
        if locating:
            logo = self.screens[1024:2048]
            result = 0, bytes(1024) if int(locate_phase) % 2 else logo[:640] + bytes(384)
            if now is not None:
                self.clock.last = result
            return result
        if message:
            page = 37
        elif command == "obtaining_ip":
            page = 15 + animation
        elif command == "first_config":
            page = 41 + int(first_config_age * 4)
        elif command == "pending":
            page = 27 + int(phase // 5) % 2
        elif command == "ready":
            first, usage, last = (4, 5, 3) if state.failover else (8, 9, 7)
            rotation = (first, usage, last) if days else (first, last)
            page = rotation[int(phase // 5) % len(rotation)]
        elif command == "data_limit":
            page = 9 if days and phase % 10 >= 5 else 29
        elif command in ("searching", "connecting", "sim_activation"):
            page = {"searching": 23, "connecting": 11, "sim_activation": 37}[command] + animation
        else:
            page = 0
        start = (2 * page + 1) * 1024
        pixels = bytearray(self.screens[start : start + 1024])

        def point(x, y, on):
            if 0 <= x < 64 and 0 <= y < 128:
                pos = y * 8 + x // 8
                mask = 1 << (x % 8)
                if on:
                    pixels[pos] |= mask
                else:
                    pixels[pos] &= ~mask

        def rectangle(x, y, w, h, on=False):
            for j in range(y, min(128, y + h)):
                for i in range(x, min(64, x + w)):
                    point(i, j, on)

        def label(text, y, font=0, x=None):
            width = FONTS[font][2]
            if x is None:
                x = (64 - width * len(text)) // 2
            for char in text:
                off = ord(char) * 8
                for row, bits in enumerate(self.fonts[font][off : off + 8]):
                    for bit in range(width):
                        point(x + bit, y + row, bits & (1 << bit))
                x += width

        if page in (3, 4, 5, 7, 8, 9):
            signal_bars(point, page, state.bars or 0)
            if page in (4, 8) and state.saving:
                rectangle(0, 70, 60, 40)
                label("LIMITING", 80, x=8)
                label("SPEED", 90, x=17)
            elif page in (5, 9):
                label(days, 66, 1)
                label(usage_text(state.rx + state.tx), 82, 2)
            else:
                label(state.rat or "--", 97)
        elif message:
            x, first, second = message
            rectangle(0, 67, 80, 50)
            label(first, 67, x=x)
            label(second, 77, x=2)
        elif page == 29:
            rectangle(0, 50, 80, 60)
            label(" CHECK ", 67, x=11)
            label(" ACCOUNT", 77, x=5)
        elif page == 28:
            for i, octet in enumerate(lan_ip.split(".") if lan_ip else ["--"] * 4):
                left, right = ((3, 33), (33, 58))[i % 2]
                label(octet, 29 + i // 2 * 13, x=left + (right - left - len(octet) * 6) // 2)
            for i, group in enumerate(mac.upper().split(":") if mac else ["--"] * 6):
                label(group, 83 + i // 3 * 14, x=7 + i % 3 * 19)
        result = page, bytes(pixels)
        if now is not None:
            self.clock.last = result
        return result
