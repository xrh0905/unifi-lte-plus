"""Typed subset of LTE system_cfg. No raw config, PIN or authentication secrets are retained."""

import re

SWITCHES = {
    "lte.status": "enabled",
    "lte.1.status": "profile_enabled",
    "lte.1.roaming": "roaming",
    "lte.1.externalantenna": "external_antenna",
    "lte.1.poepassthrough": "poe_passthrough",
}
BOOLS = {
    "enabled": True,
    "yes": True,
    "true": True,
    "1": True,
    "on": True,
    "disabled": False,
    "no": False,
    "false": False,
    "0": False,
    "off": False,
}


def parse_settings(kv):
    settings = {}
    invalid = []
    for key, field in SWITCHES.items():
        if key in kv:
            flag = BOOLS.get(kv[key].lower())
            if flag is None:
                invalid.append(key)
            settings[field] = flag
    for name in ("apn", "auth"):
        key = "lte.1." + name
        value = kv.get(key, "")
        if re.fullmatch(r"[a-zA-Z0-9_.+:/ -]{0,100}", value):
            settings[name] = value.upper() if name == "auth" else value
        else:
            invalid.append(key)
    for field in ("username", "password"):
        settings[field + "_configured"] = bool(kv.get("lte.1." + field))
    mode = kv.get("lte.failovermode", "")
    if re.fullmatch("[A-Za-z0-9_-]{0,32}", mode):
        settings["mode"] = mode
    else:
        invalid.append("lte.failovermode")
    settings["thresholds"] = []
    for name in ["soft", "hard", *(f"threshold.{i}" for i in range(1, 7))]:
        key = "lte.datalimit." + name
        if key not in kv:
            continue
        raw = kv[key]
        if not re.fullmatch(r"-?[0-9]{1,19}", raw):
            invalid.append(key)
            continue
        if name.startswith("threshold"):
            settings["thresholds"].append(int(raw))
        else:
            settings[name] = int(raw)
    if invalid:
        settings["unparsed"] = invalid
    return settings
