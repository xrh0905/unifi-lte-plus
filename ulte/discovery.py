"""IPv4 discovery on the selected LAN only."""

import asyncio
import os
import re
import socket
import struct
import subprocess
import time
from ipaddress import IPv4Address

from . import FIRMWARE, HOST, MODEL
from .inform import mac_bytes

GROUP = "233.89.188.1"
PORT = 10001


def option43(text):
    for line in text.splitlines():
        if not re.search(
            r"(vendor_encapsulated_options|vendor_specific_information|option_43)\s*=", line
        ):
            continue
        try:
            buf = bytes.fromhex(
                line.split("=", 1)[1].replace("\\", "").replace(":", "").strip().removeprefix("0x")
            )
        except ValueError:
            continue
        while len(buf) >= 2:
            tag, n = buf[:2]
            if tag == 1 and n == 4 and len(buf) >= 6:
                return str(IPv4Address(buf[2:6]))
            buf = buf[n + 2 :]


def candidates(lan):
    ips = []
    try:
        leases = subprocess.run(
            ["nmcli", "-g", "DHCP4.OPTION", "device", "show", lan.name],
            timeout=2,
            env={**os.environ, "LC_ALL": "C"},
            text=True,
            capture_output=True,
            check=False,
        )
        if addr := option43(leases.stdout):
            ips.append((addr, "DHCP 43"))
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        ips.extend(
            (i[4][0], "DNS unifi")
            for i in socket.getaddrinfo("unifi", 8080, socket.AF_INET, socket.SOCK_STREAM)
        )
    except OSError:
        pass
    if lan.gateway:
        ips.append((lan.gateway, "默认网关"))
    found = {}
    for addr, source in ips:
        if (
            addr != lan.ip
            and IPv4Address(addr) in lan.network
            and IPv4Address(addr) not in (lan.network.broadcast_address, lan.network.network_address)
        ):
            found.setdefault(addr, source)
    return list(found.items())


def packet(version, command, lan, mac, default, sequence, uptime, firmware=FIRMWARE, hostname=HOST):
    raw = mac_bytes(mac)
    fields = [
        (1, raw),
        (2, raw + socket.inet_aton(lan.ip)),
        (3, ("IL.qca956x.v" + firmware).encode()),
        (10, struct.pack(">I", uptime)),
        (11, hostname.encode()),
        (12, MODEL.encode()),
    ]
    if version == 2:
        fields.extend(
            [
                (18, struct.pack(">I", sequence)),
                (19, raw.hex().upper().encode()),
                (21, MODEL.encode()),
                (23, bytes([int(default)])),
                (27, firmware.encode()),
            ]
        )
    data = b"".join(struct.pack(">BH", k, len(v)) + v for k, v in fields)
    return struct.pack(">BBH", version, command, len(data)) + data


class Discovery(asyncio.DatagramProtocol):
    def __init__(self, agent):
        self.agent = agent
        self.seq = 0
        self.received = 0
        self.sent = 0
        self.last = 0.0

    async def open(self):
        lan = self.agent.lan
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, lan.name.encode() + b"\0")
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(lan.ip))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
            sock.bind(("", PORT))
            sock.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                socket.inet_aton(GROUP) + socket.inet_aton(lan.ip),
            )
            await asyncio.get_running_loop().create_datagram_endpoint(lambda: self, sock=sock)
        except BaseException:
            sock.close()
            raise

    def connection_made(self, transport):
        self.transport = transport

    def send(self, addr, version=2, cmd=6):
        self.seq = (self.seq + 1) % 2**32
        self.transport.sendto(
            packet(
                version,
                cmd,
                self.agent.lan,
                self.agent.mac,
                not self.agent.adopted,
                self.seq,
                self.agent.uptime,
                self.agent.firmware,
                self.agent.hostname,
            ),
            addr,
        )
        self.sent += 1

    def datagram_received(self, data, addr):
        if data not in (b"\x01\0\0\0", b"\x02\x08\0\0", b"\x02\0\0\0"):
            return
        ip = IPv4Address(addr[0])
        lan = self.agent.lan
        if ip not in lan.network or ip in (lan.network.broadcast_address, lan.network.network_address):
            return
        now = time.monotonic()
        if now - self.last < 0.2:
            return
        self.last = now
        self.received += 1
        self.send(addr, data[0], 0 if data[0] == 1 else (9 if data[1] == 8 else 6))

    async def announce(self):
        while True:
            if not self.agent.adopted:
                self.send((GROUP, PORT))
            await asyncio.sleep(30)
