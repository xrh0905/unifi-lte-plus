"""Static, digest-pinned 7.0.110 import. No kernel module or firmware execution."""

import hashlib
import json
import tarfile
from pathlib import Path

import zstandard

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


class Panel:
    def __init__(self, directory):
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
        self, state, *, phase=0, locating=False, locate_phase=0, adoption="", active=False, progress=0
    ):
        if not self.ready:
            return None
        scene = state.scene
        sim_message = {
            "no_sim": (7, " INSERT ", " SIM CARD"),
            "pin": (2, " PIN CODE", " REQUIRED"),
            "puk": (2, " PUK CODE", " REQUIRED"),
        }
        page = 0
        if scene in sim_message:
            page = 37
        elif scene == "offline":
            page = 33
        elif scene == "searching":
            page = 23 + phase % 4
        elif scene in ("registered", "connecting"):
            page = 11 + phase % 4
        elif scene == "disconnected":
            page = 31
        elif scene == "unreachable":
            page = 30
        elif scene == "quota":
            page = 29
        elif state.connected:
            page = ((4, 5, 3) if active else (8, 9, 7))[(phase // 5) % 3]
            if scene == "limited":
                page = 8
            elif scene == "standby" and adoption == "adopting":
                page = 10
            elif scene == "standby" and adoption == "pending" and phase % 20 >= 15:
                page = 27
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

        # Erase the unused bars from the original full-strength art, retaining the rounded caps.
        if page in (3, 4, 5, 7, 8, 9):
            big = page in (3, 7)
            x = (8 if page == 3 else 9) if big else 25
            y = 38 if big else (42 if page in (5, 9) else 35)
            for i in range(state.bars or 0, 5):
                rectangle(x + i * (10 if big else 3), y, 7 if big else 2, 34 if big else 12)
            if scene == "limited":
                rectangle(0, 70, 60, 40)
                label("LIMITING", 80, x=8)
                label("SPEED", 90, x=17)
            elif page in (5, 9):
                total = (state.rx + state.tx) / 1024**3
                label("01-30" if state.source == "mock" else "USAGE", 66, 1)
                value = f"{total:.2f} GB" if total < 10 else f"{total:.1f} GB"
                label(value if state.usage_period else "--", 82, 2)
            else:
                label(state.rat or "--", 97)
        elif page == 37:
            x, first, second = sim_message[scene]
            rectangle(0, 67, 80, 50)
            label(first, 67, x=x)
            label(second, 77, x=2)
        elif page == 10:
            rectangle(12, 81, round(min(100, max(0, progress)) * 42 / 100), 2, True)
        if locating and locate_phase % 2 == 0:
            pixels = bytearray(b ^ 255 for b in pixels)
        return page, bytes(pixels)
