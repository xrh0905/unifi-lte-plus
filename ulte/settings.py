"""Typed LTE system_cfg subset. No raw config, PIN or authentication secrets are retained."""

import re

SWITCHES = {
    "lte.status": "enabled",
    "lte.1.status": "profile_enabled",
    "lte.1.roaming": "roaming",
    "lte.1.externalantenna": "external_antenna",
    "lte.1.poepassthrough": "poe_passthrough",
}
BOOLS = {
    **dict.fromkeys(("on", "enabled", "1", "enable", "active", "true", "yes"), True),
    **dict.fromkeys(("off", "disabled", "0", "disable", "inactive", "false", "no"), False),
}
DATA = {
    "lte.datalimit.soft": "soft",
    "lte.datalimit.hard": "hard",
    "lte.datalimit.startday": "startday",
    "lte.datasaving.limit.monthly": "monthly_limit",
    "lte.datasaving.limit.activity": "activity_limit",
    "lte.datasaving.throttle.tx": "throttle_tx",
    "lte.datasaving.throttle.rx": "throttle_rx",
}
AUTH_TYPES = ("NONE", "PAP", "CHAP", "PAP-CHAP")


def parse_settings(kv):
    settings = {}
    invalid = []
    for key, field in SWITCHES.items():
        if key in kv:
            flag = BOOLS.get(kv[key].lower())
            if flag is None:
                invalid.append(key)
            settings[field] = flag
    apn = kv.get("lte.1.apn", "")
    if re.fullmatch(r"[a-zA-Z0-9_.-]{0,100}", apn):
        settings["apn"] = apn
    else:
        invalid.append("lte.1.apn")
    auth = kv.get("lte.1.auth", "")
    settings["auth"] = auth if auth in AUTH_TYPES else ("NONE" if auth else "")
    for field in ("username", "password"):
        settings[field + "_configured"] = bool(kv.get("lte.1." + field))
    settings["pin_configured"] = bool(kv.get("lte.simpin.pin"))
    settings["pin_requested"] = kv.get("lte.simpin.status") == "enabled"
    mode = kv.get("lte.failovermode", "")
    if re.fullmatch("[A-Za-z0-9_-]{0,32}", mode):
        settings["mode"] = mode
    else:
        invalid.append("lte.failovermode")
    for key, field in DATA.items():
        if key not in kv:
            continue
        raw = kv[key]
        maximum = 2**31 - 1 if field.startswith("throttle") else 2**63 - 1
        if not re.fullmatch(r"[0-9]{1,19}", raw) or int(raw) > maximum:
            invalid.append(key)
            continue
        value = int(raw)
        settings[field] = 1 if field == "startday" and not 1 <= value <= 31 else value
    settings["thresholds"] = []
    for i in range(1, 9):
        key = f"lte.datalimit.threshold.{i}"
        if key not in kv:
            break
        raw = kv[key]
        if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) > 100:
            invalid.append(key)
            break
        settings["thresholds"].append(int(raw))
    if invalid:
        settings["unparsed"] = invalid
    return settings


def profile_command(msg):
    """mcad lte-set-profile. Never pass through a controller username or password."""
    apn = msg.get("lte-apn")
    auth = msg.get("lte-auth-type", "NONE")
    roaming = msg.get("lte-roaming-allowed", False)
    if (
        not isinstance(apn, str)
        or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", apn)
        or auth not in AUTH_TYPES
        or type(roaming) not in (bool, int)
        or not all(isinstance(msg.get(k, ""), str) for k in ("lte-username", "lte-password"))
    ):
        raise ValueError("Invalid LTE profile")
    return {
        "apn": apn,
        "auth": auth,
        "roaming": bool(roaming),
        "username_configured": bool(msg.get("lte-username")),
        "password_configured": bool(msg.get("lte-password")),
    }
