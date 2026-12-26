"""Explicit, IPv4-only, non-autoconnecting NetworkManager test sessions."""

import re
import uuid
from dataclasses import dataclass, field

from dbus_fast import Variant

from .bus import DEVICE, NM, NM_PATH, Unavailable

TABLE = 7600


@dataclass(frozen=True)
class Profile:
    apn: str = field(default="", repr=False)
    roaming: bool = False
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    auth: str = ""

    def __post_init__(self):
        if not isinstance(self.apn, str) or (
            self.apn
            and not re.fullmatch(
                r"(?=.{1,100}$)[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)*",
                self.apn,
            )
        ):
            raise ValueError("Invalid APN")
        if self.auth not in ("", "NONE", "PAP", "CHAP", "PAP-CHAP"):
            raise ValueError("Invalid authentication type")
        if type(self.roaming) is not bool:
            raise ValueError("Invalid roaming setting")
        for value in (self.username, self.password):
            if not isinstance(value, str) or not re.fullmatch(r"[ -~]{0,127}", value):
                raise ValueError("Invalid credentials")
        if (self.password and not self.username) or (self.username and not self.apn):
            raise ValueError("Credentials require manual APN and username")

    def auth_options(self):
        # NM's broadband backend maps these flags to MMBearerAllowedAuth
        # even for a QMI bearer. Never accept PPP as a data interface.
        if not self.auth:
            return {}
        return {
            "noauth": self.auth == "NONE",
            "refuse-pap": "PAP" not in self.auth,
            "refuse-chap": "CHAP" not in self.auth,
            "refuse-mschap": True,
            "refuse-mschapv2": True,
            "refuse-eap": True,
        }

    def settings(self, target):
        gsm = {
            "device-id": Variant("s", target.equipment),
            "sim-id": Variant("s", target.iccid),
            "home-only": Variant("b", not self.roaming),
            "auto-config": Variant("b", not self.apn),
        }
        if self.apn:
            gsm["apn"] = Variant("s", self.apn)
        if self.username:
            gsm["username"] = Variant("s", self.username)
            gsm["password"] = Variant("s", self.password)
            gsm["password-flags"] = Variant("u", 2)  # NM_SETTING_SECRET_FLAG_NOT_SAVED
        settings = {
            "connection": {
                "type": Variant("s", "gsm"),
                "id": Variant("s", "ULTE stage 2"),
                "uuid": Variant("s", str(uuid.uuid4())),
                "autoconnect": Variant("b", False),
            },
            "gsm": gsm,
            "ipv4": {
                "method": Variant("s", "auto"),
                "may-fail": Variant("b", False),
                "never-default": Variant("b", True),
                "ignore-auto-dns": Variant("b", True),
                "ignore-auto-routes": Variant("b", True),
                "route-table": Variant("u", TABLE),
            },
            "ipv6": {"method": Variant("s", "disabled")},
        }
        if options := self.auth_options():
            settings["ppp"] = {name: Variant("b", value) for name, value in options.items()}
        return settings


async def activate(bus, before, profile):
    t = before.target
    s = before.radio
    if (
        not t
        or not t.nm
        or not t.device
        or not t.equipment
        or not t.iccid
        or s.sim != "ready"
        or not s.registered
        or s.bearer
        or before.active != "/"
        or before.nm_state != 30
    ):
        raise Unavailable("not_ready")
    if s.registration != "home" and not (profile.roaming and s.registration == "roaming"):
        raise Unavailable("roaming_blocked")
    modem = await bus.properties(t.nm, t.device, DEVICE + ".Modem")
    if modem.get("DeviceId") != t.equipment:
        raise Unavailable("device_changed")
    options = {"persist": Variant("s", "volatile"), "bind-activation": Variant("s", "dbus-client")}
    # An explicit NM object plus both GSM constraints keep the activation tied to this SIM.
    _, active, _ = await bus.call(
        t.nm,
        NM_PATH,
        NM,
        "AddAndActivateConnection2",
        "a{sa{sv}}ooa{sv}",
        [profile.settings(t), t.device, "/", options],
    )
    return t.nm, active


async def deactivate(bus, owned):
    owner, active = owned
    await bus.call(owner, NM_PATH, NM, "DeactivateConnection", "o", [active])


async def verify_profile(bus, after, profile):
    t = after.target
    applied, _ = await bus.call(t.nm, t.device, DEVICE, "GetAppliedConnection", "u", [0])
    gsm = applied.get("gsm", {})
    ip = applied.get("ipv4", {})
    auth = applied.get("ppp", {})
    return (
        gsm.get("device-id") == t.equipment
        and gsm.get("sim-id") == t.iccid
        and gsm.get("home-only", False) is (not profile.roaming)
        and gsm.get("auto-config", False) is (not profile.apn)
        and (not profile.apn or (gsm.get("apn") == profile.apn and after.radio.apn == profile.apn))
        and (not profile.username or gsm.get("username") == profile.username)
        and all(auth.get(k, k == "noauth") is v for k, v in profile.auth_options().items())
        and (not profile.auth or after.radio.auth_type == profile.auth)
        and applied.get("connection", {}).get("autoconnect") is False
        and applied.get("ipv6", {}).get("method") == "disabled"
        and ip.get("never-default")
        and ip.get("ignore-auto-dns")
        and ip.get("ignore-auto-routes")
        and ip.get("route-table") == TABLE
    )
