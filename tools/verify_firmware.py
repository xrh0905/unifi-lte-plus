"""Read immutable evidence from the supplied 7.0.110 archive without installing it."""

import argparse
import hashlib
import struct
import tarfile
from pathlib import Path

import zstandard

from ulte import FIRMWARE, firmware, oled

ROOT = "u-lte-emu/rootfs/"
HASHES = {
    "usr/etc/.version": "a528e37371630fa3cef2690962d1b9f248df195404294142e515ae0ea2cbe520",
    "usr/etc/.build": "4bbeae30c1a5c15460dc937a627ddce9a15de5ceeba918228c98879fe355ec83",
    "usr/etc/default-e612.cfg": "e3268e8cc5469c931c6d405574d974661716407e7700c080e8a98c1e3e6f014f",
    "usr/etc/syswrapper.sh": "4166afe54b037a9fd2da2330aeff88b34349eef16a29373d68eed8512f5a20fa",
    "usr/bin/ultedisplayd": "1812a7b42172e47485708617ae1018daacd2cd23da86885dbf7d50f51cc5a887",
    "usr/bin/uiwwand": "976d8d3dc6bea84d3be73b1a9525cbc679b8d81268435138c68c124761bad05f",
    "usr/bin/mcad": "7ad46754c2134991d02502c4c625ba09bd43a40c329aa83d261b0005047dccbf",
    "usr/lib/libubnt.so.1.0.0": "b21588833acf1ddcc81928aeb46ae3b9fb3cabad3a484dbe5a57610cd09cd2f9",
    "sbin/ubntbox": "3c6978ee6b5c0ae08315e879e47e5ebcb0f91dd72730508bb4541b31d0d2002a",
    "lib/modules/4.4.153/ssd1317fb-spi.ko": "2e6fb8b4301a7b825975580aba04118e2f3c3b67204f374966c4ff3e5cf53f09",
    "etc/ltecfg/ulte_common.sh": "73b18ef5e7a06285a608a53c41cc787bac4860746b6668965619c414079be2f1",
    "etc/ltecfg/uiwwand_event.sh": "47a873c5601255effa296c90fe613c0dfb0e74ac19868b5ac1d13183375a315e",
    "etc/ltecfg/uiwwand_stats.sh": "e215f16f7f61301f24451dfca8caf21ccf7b46929433f8a385b3f0247df4cc9c",
    "etc/ltecfg/ulte_connectivity_check.sh": "e5122ad18ab1d86ce7ee97a4200fe1fbf829b807cd5666687c35faa525946e30",
    "etc/ltecfg/ulte_mca_report.sh": "4e9856505491e0e8a29150e93c0a75df63df125f81b7d19252a0f438b3c84bb2",
    "etc/ltecfg/activate_lte_failover_tunnel.sh": "ce6e3e97b1db98de85cd90e9f11366b41c6901573f5e48683fa6c0e4cdc5ce32",
}


def samples(archive):
    """Read pinned regular members only. Never follow archive paths or links."""
    found = {}
    with (
        archive.open("rb") as src,
        zstandard.ZstdDecompressor().stream_reader(src) as stream,
        tarfile.open(mode="r|", fileobj=stream) as files,
    ):
        for member in files:
            if not member.name.startswith(ROOT):
                continue
            name = member.name.removeprefix(ROOT)
            if name not in HASHES:
                continue
            if not member.isfile() or not 0 < member.size <= 8 * 1024**2:
                raise ValueError("invalid firmware member: " + name)
            data = files.extractfile(member).read()
            if hashlib.sha256(data).hexdigest() != HASHES[name]:
                raise ValueError("different firmware: " + name)
            found[name] = data
            if len(found) == len(HASHES):
                return found
    raise ValueError("missing members: " + ", ".join(sorted(HASHES.keys() - found.keys())))


def matrix(raw):
    """uiwwand big-endian data and read-only strings, for this digest only."""

    def names(offset, count, prefix):
        pointers = struct.unpack_from(f">{count}I", raw, offset)
        return [
            raw[p - 0x400000 :].split(b"\x00", 1)[0].decode("ascii").removeprefix(prefix)
            for p in pointers
        ]

    events = names(0x226E0, 10, "EVENT_")
    states = [s.lower() for s in names(0x2270C, 8, "STATE_")]
    result = {}
    for i, state in enumerate(states):
        row = struct.unpack_from(">10I", raw, 0x22730 + 40 * i)
        if any(row):
            result[state] = {events[j]: states[n] for j, n in enumerate(row) if n}
    return result


def check(archive):
    data = samples(archive)
    version = data["usr/etc/.version"].strip().decode("ascii")
    build = data["usr/etc/.build"].strip().decode("ascii")
    if f"{version}.{build}" != FIRMWARE:
        raise ValueError("reported firmware differs from reference version and build")
    if HASHES[oled.DRIVER.removeprefix(ROOT)] != oled.SHA:
        raise ValueError("driver digest differs")
    if b"lte.1.status=" in data["usr/etc/default-e612.cfg"]:
        raise ValueError("e612 LTE default changed")
    raw = data["usr/bin/uiwwand"]
    expected = matrix(raw)
    if expected != firmware.TRANSITIONS:
        raise ValueError("event transitions differ")
    for i, name in enumerate(firmware.SIGNALS):
        if name.encode("ascii") + b"\x00" not in raw[0x1E240:0x1E2F0] or not name.endswith(f"({i})"):
            raise ValueError("signal labels differ")
    for axis, start in enumerate((0x22908, 0x22920)):
        thresholds = struct.unpack_from(">6I", raw, start)
        if thresholds[-1] != 0:
            raise ValueError("invalid signal terminator")
        for n, threshold in enumerate(thresholds[:-1]):
            for delta in (-1, 0, 1):
                signals = [None, None]
                signals[axis] = -threshold + delta
                if firmware.lte_bars(*signals) != n + (delta > 0):
                    raise ValueError("incorrect signal threshold")
    ub = data["sbin/ubntbox"]
    threshold = struct.unpack_from(">I", ub, 0x6B9A8)[0]
    correction = struct.unpack_from(">i", ub, 0x6BA04)[0]
    if (
        firmware.cutoff(threshold) != threshold
        or firmware.cutoff(threshold + 1) != threshold + 1 + correction
    ):
        raise ValueError("incorrect hard limit reserve")
    print(
        f"ULTEPEU {FIRMWARE}: {len(data)} SHA-256 matches, {sum(map(len, expected.values()))} transitions,"
        " 6 labels, 10 signal thresholds and hard limit reserve OK"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    check(parser.parse_args().archive)
