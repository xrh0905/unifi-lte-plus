"""Normalize a single ModemManager + NetworkManager observation without connecting."""

import math
import re
import time
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

from ..firmware import lte_bars
from ..modem import Snapshot
from .bus import DBUS, DEVICE, MM, MM_PATH, MODEM, NM, NM_PATH, SIGNAL, Unavailable

# Values from ModemManager-enums.h. CurrentBands is a permitted set, not the serving band.
REGISTRATION = {
    0: "idle",
    1: "home",
    2: "searching",
    3: "denied",
    4: "unknown",
    5: "roaming",
    6: "sms_only",
    7: "sms_only",
    8: "emergency",
    9: "home",
    10: "roaming",
    11: "restricted",
}
TECHNOLOGIES = (
    (1 << 15, "5G"),
    (1 << 14, "LTE"),
    (1 << 9, "HSPA+"),
    (0x1C0, "HSPA"),
    (1 << 5, "UMTS"),
    (1 << 4, "EDGE"),
    (1 << 3, "GPRS"),
    (6, "GSM"),
)
DRIVERS = {6: ("QMI", "qmi_wwan"), 7: ("MBIM", "cdc_mbim")}


@dataclass(frozen=True, repr=False)
class Target:
    mm: str
    modem: str
    uid: str
    equipment: str
    sim: str
    iccid: str | None
    nm: str | None
    device: str | None


@dataclass(frozen=True, repr=False)
class Observation:
    radio: Snapshot
    target: Target | None = None
    active: str = "/"
    bearer: str = "/"
    stats: tuple[int, int, int] | None = None
    nm_state: int | None = None
    signal_rate: int | None = None

    @property
    def session(self):
        return self.target, self.active, self.bearer, self.radio.connected


def missing(issue):
    return Observation(Snapshot(time.time(), 0, "offline", "sim7600", "", issue=issue))


def usb_parent(modem):
    # With ID_MM_PHYSDEV_UID, Device is the user label and Physdev is the sysfs path.
    path = Path(modem.get("Physdev") or modem.get("Device") or "/")
    if not path.is_relative_to("/sys/devices") or ".." in path.parts:
        return False
    try:
        vendor = (path / "idVendor").read_text().strip()
        product = (path / "idProduct").read_text().strip()
    except OSError:
        return False
    return vendor == "1e0e" and product in ("9001", "9003")


def select_modem(objects, uid, is_target=usb_parent):
    candidates = []
    for path, interfaces in objects.items():
        m = interfaces.get(MODEM)
        if not m or not m.get("Device") or (uid and m["Device"] != uid):
            continue
        if is_target(m):
            candidates.append((path, interfaces))
    if not candidates:
        raise Unavailable("no_device")
    if len(candidates) != 1:
        raise Unavailable("ambiguous_device")
    path, interfaces = candidates[0]
    m = interfaces[MODEM]
    if not re.fullmatch(r"(?:SIMCOM[_ -])?SIM7600[A-Z0-9_-]*", m.get("Model", ""), re.IGNORECASE):
        raise Unavailable("unsupported_model")
    ports = dict(m.get("Ports", ()))
    mode = DRIVERS.get(ports.get(m.get("PrimaryPort")))
    if not mode or mode[1] not in m.get("Drivers", ()):
        raise Unavailable("unsupported_protocol")
    return path, interfaces, mode[0]


def sim_state(m):
    if m.get("State") == -1 and m.get("StateFailedReason") == 2:
        return "absent"
    lock = m.get("UnlockRequired")
    if lock == 2:
        return "pin"
    if lock == 4:
        return "puk"
    # PIN2/PUK2 only limit specific SIM functions and do not require SendPin.
    if lock in (1, 3, 5) and m.get("State", 0) >= 3 and m.get("Sim", "/") != "/":
        return "ready"
    return "unknown"


def ip4(value):
    try:
        addr = IPv4Address(value)
    except ValueError:
        return None
    if addr.is_unspecified or addr.is_multicast or addr.is_loopback or addr.is_link_local:
        return None
    return str(addr)


def metric(value, lower, upper):
    if type(value) in (int, float) and math.isfinite(value) and lower <= value <= upper:
        return round(value, 1)
    return None


def mobile_fields(interfaces, sim):
    m = interfaces[MODEM]
    cell = interfaces.get(MODEM + ".Modem3gpp", {})
    state = m.get("State", 0)
    status = sim_state(m)
    lock = m.get("UnlockRequired")
    sim_code = sim.get("OperatorIdentifier", "")
    if not re.fullmatch(r"[0-9]{5,6}", sim_code):
        sim_code = ""
    registration = REGISTRATION.get(cell.get("RegistrationState"), "unknown")
    registered = status == "ready" and state >= 8 and registration in ("home", "roaming")
    rat = next((name for bits, name in TECHNOLOGIES if bits & m.get("AccessTechnologies", 0)), None)
    quality, fresh = m.get("SignalQuality", (None, False))
    if not (registered and fresh and type(quality) is int and 0 <= quality <= 100):
        quality = None
    metrics = interfaces.get(SIGNAL, {}).get("Lte", {}) if registered and rat == "LTE" else {}
    rsrp = metric(metrics.get("rsrp"), -160, -20)
    rsrq = metric(metrics.get("rsrq"), -50, 10)
    bars = lte_bars(rsrp, rsrq)
    if bars is None and quality is not None:
        bars = (quality + 19) // 20
    facility = cell.get("EnabledFacilityLocks")
    pin_lock = None
    if status in ("pin", "puk"):
        pin_lock = True
    elif status == "ready" and type(facility) is int:
        pin_lock = bool(facility & 1)
    retries = m.get("UnlockRetries", {})
    pin_retries = retries.get(2) if status in ("ready", "pin", "puk") else None
    if status == "puk":
        pin_retries = 0
    issue = None
    if status in ("pin", "puk", "absent"):
        scene = "no_sim" if status == "absent" else status
    elif state == -1:
        scene, issue = "offline", "modem_failed"
    elif state in (3, 4):
        scene, issue = "offline", "radio_disabled"
    elif status != "ready":
        scene, issue = "boot", "sim_unknown"
    elif registered:
        scene = "connecting" if state == 10 else "registered"
    elif registration in ("denied", "restricted", "sms_only", "emergency"):
        scene, issue = "disconnected", registration
    else:
        scene = "searching"
    return {
        "scene": scene,
        "issue": issue,
        "model": m["Model"],
        "revision": m.get("Revision") or None,
        "plugin": m.get("Plugin") or None,
        "sim": status,
        "enabled": state >= 6 if state >= 3 else None,
        "imei": cell.get("Imei") or m.get("EquipmentIdentifier") or None,
        "iccid": sim.get("SimIdentifier") or None,
        "mcc": sim_code[:3] or None,
        "mnc": sim_code[3:] or None,
        "spn": sim.get("OperatorName") or None,
        "retries": retries.get(lock) if status in ("pin", "puk") else None,
        "pin_lock": pin_lock,
        "pin_verified": (status == "ready") if pin_lock is not None else None,
        "pin_retries": pin_retries,
        "registered": registered,
        "registration": registration if state >= 6 else None,
        "packet_attached": {1: False, 2: True}.get(cell.get("PacketServiceState"))
        if state >= 6
        else None,
        "operator": (cell.get("OperatorName") or cell.get("OperatorCode") or None)
        if registered
        else None,
        "rat": rat if registered else None,
        "quality": quality,
        "bars": bars,
        "rsrp": rsrp,
        "rsrq": rsrq,
        "rssi": metric(metrics.get("rssi"), -150, 0),
        "snr": metric(metrics.get("snr"), -50, 70),
        "sms_supported": MODEM + ".Messaging" in interfaces,
        "voice_supported": MODEM + ".Voice" in interfaces,
    }


def session_fields(m, device, bearer, ip_config):
    """Require both managers to agree about the interface and the host IPv4 session."""
    if not bearer:
        return {}
    interface = bearer.get("Interface")
    v4 = bearer.get("Ip4Config", {})
    if v4.get("method") == 1 or (interface, 2) not in [tuple(p) for p in m["Ports"]]:
        return {"issue": "unsupported_protocol"}
    if (
        m.get("State") != 11
        or device.get("State") != 100
        or device.get("IpInterface") != interface
        or device.get("ActiveConnection", "/") == "/"
        or v4.get("method") not in (2, 3)
    ):
        return {"issue": "session_unconfirmed"}
    addresses = ip_config.get("AddressData", [])
    if len(addresses) != 1 or not (address := ip4(addresses[0].get("address"))):
        return {"issue": "ipv4_unconfirmed"}
    if v4.get("method") == 2 and address != v4.get("address"):
        return {"issue": "ipv4_unconfirmed"}
    props = bearer.get("Properties", {})
    dns = tuple(ip for key in ("dns1", "dns2", "dns3") if (ip := ip4(v4.get(key))))
    return {
        "scene": "standby",
        "connected": True,
        "ip": address,
        "interface": interface,
        "gateway": ip4(v4.get("gateway")) or ip4(ip_config.get("Gateway")),
        "prefix": addresses[0].get("prefix"),
        "dns": dns,
        "mtu": device.get("Mtu") or v4.get("mtu") or None,
        "apn": props.get("apn") or None,
        "auth_type": {1: "NONE", 2: "PAP", 4: "CHAP", 6: "PAP-CHAP"}.get(props.get("allowed-auth")),
        "allow_roaming": props.get("allow-roaming"),
        "pdp_type": "IPV4",
    }


async def nm_device(bus, owner, path, primary):
    if not owner:
        return None, {}, "nm_missing"
    [devices] = await bus.call(owner, NM_PATH, NM, "GetDevices")
    matches = []
    for device in devices:
        properties = await bus.properties(owner, device, DEVICE)
        if properties.get("DeviceType") == 8 and properties.get("Udi") == path:
            matches.append((device, properties))
    if len(matches) != 1:
        return None, {}, "ambiguous_nm" if matches else "nm_missing"
    device, props = matches[0]
    if props.get("Interface") != primary or not props.get("Managed"):
        return None, {}, "nm_unmanaged"
    return device, props, None


async def observe(bus, uid, is_target=usb_parent):
    await bus.open()
    mm = await bus.owner(MM)
    [objects] = await bus.call(mm, MM_PATH, DBUS + ".ObjectManager", "GetManagedObjects")
    path, interfaces, protocol = select_modem(objects, uid, is_target)
    m = interfaces[MODEM]
    sim_path = m.get("Sim", "/")
    sim = await bus.properties(mm, sim_path, MM + ".Sim") if sim_path != "/" else {}
    if sim.get("Active") is False:
        raise Unavailable("sim_inactive")
    fields = mobile_fields(interfaces, sim)
    # The initial EPS bearer is negotiated during registration. Its APN and
    # address are not proof of a data session on the host.
    initial = interfaces.get(MODEM + ".Modem3gpp", {}).get("InitialEpsBearer")
    if initial == "/":
        fields["initial_bearer"] = False
    elif initial and fields["registered"]:
        try:
            eps = await bus.properties(mm, initial, MM + ".Bearer")
        except Unavailable:
            pass
        else:
            if eps.get("BearerType") == 2 and type(eps.get("Connected")) is bool:
                fields["initial_bearer"] = eps["Connected"]
    nm = await bus.owner(NM)
    dev, device, issue = await nm_device(bus, nm, path, m["PrimaryPort"])
    active = device.get("ActiveConnection", "/")
    target = Target(
        mm, path, m["Device"], m.get("DeviceIdentifier", ""), sim_path, fields["iccid"], nm, dev
    )
    connected = []
    for bpath in m.get("Bearers", []):
        b = await bus.properties(mm, bpath, MM + ".Bearer")
        if bpath != initial and b.get("Connected") and b.get("BearerType") == 1:
            connected.append((bpath, b))
    bpath, bearer = connected[0] if len(connected) == 1 else ("/", {})
    if len(connected) > 1:
        issue = "ambiguous_bearer"
    elif fields["registered"] and bearer and dev:
        ip_path = device.get("Ip4Config", "/")
        config = await bus.properties(nm, ip_path, NM + ".IP4Config") if ip_path != "/" else {}
        fields.update(session_fields(m, device, bearer, config))
        if fields.get("connected") and fields.get("allow_roaming") is None:
            # MM omits allow-roaming for some active profiles. NM omits
            # home-only when it has its documented default value (false).
            try:
                applied, _ = await bus.call(nm, dev, DEVICE, "GetAppliedConnection", "u", [0])
            except Unavailable:
                pass
            else:
                gsm = applied.get("gsm", {})
                if (
                    target.equipment
                    and target.iccid
                    and gsm.get("device-id") == target.equipment
                    and gsm.get("sim-id") == target.iccid
                    and type(gsm.get("home-only", False)) is bool
                ):
                    fields["allow_roaming"] = not gsm.get("home-only", False)
    fields["issue"] = fields["issue"] or issue
    # Updating identities invalidate this entire multi-call read. Do not combine two SIMs.
    [current] = await bus.call(mm, path, DBUS + ".Properties", "Get", "ss", [MODEM, "Sim"])
    if current != sim_path:
        raise Unavailable("device_changed")
    if current != "/":
        [current_id] = await bus.call(
            mm, current, DBUS + ".Properties", "Get", "ss", [MM + ".Sim", "SimIdentifier"]
        )
        if (current_id or None) != target.iccid:
            raise Unavailable("device_changed")
    if dev:
        [current_active] = await bus.call(
            nm, dev, DBUS + ".Properties", "Get", "ss", [DEVICE, "ActiveConnection"]
        )
        if current_active != active:
            raise Unavailable("session_changed")
    if await bus.owner(MM) != mm or await bus.owner(NM) != nm:
        raise Unavailable("device_changed")
    radio = Snapshot(
        time.time(),
        0,
        source="sim7600",
        device=target.uid,
        protocol=protocol,
        bearer=bool(connected),
        managed=bool(dev),
        **fields,
    )
    stats = bearer.get("Stats", {})
    counts = tuple(stats.get(k) for k in ("start-date", "rx-bytes", "tx-bytes"))
    if not (
        bearer.get("ReloadStatsSupported")
        and radio.connected
        and all(type(n) is int and n >= 0 for n in counts)
        and 0 < counts[0] <= radio.timestamp
    ):
        counts = None
    return Observation(
        radio,
        target,
        active,
        bpath,
        counts,
        device.get("State"),
        interfaces.get(SIGNAL, {}).get("Rate"),
    )
