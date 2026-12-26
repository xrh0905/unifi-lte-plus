"""ULTEPEU inform. Structural fields and Linux counters adapted from uhg."""

import time

from . import MODEL
from .firmware import SIGNALS, state


def lte_fields(s):
    """ulte_mca_report.sh then mcad 0x412150. Absent measurements stay absent."""
    status = state(s)
    if status == "modem_init":
        return {}
    ready = status == "ready"
    fields = {
        "lte_state": status,
        "lte_connected": "yes" if ready else "no",
        "lte_radio": {"ready": "home", "data_limit": "suspended"}.get(status, "searching"),
        "lte_pdptype": "IPV4",
        "lte_apn": s.apn,
        "lte_auth_type": s.auth_type,
        "lte_imei": s.imei,
        "lte_iccid": s.iccid,
        "lte_sim_spn": s.spn,
        "lte_sim_incompatible": s.sim_incompatible,
        "sim_pin_lock": s.pin_lock,
        "sim_pin_verified": s.pin_verified,
        "sim_pin_tries_remaining": s.pin_retries,
        # Network 11.1.65 also uses these names in the U-LTE Pro PIN form.
        "lte_is_sim_pin_required": s.pin_lock,
        "lte_is_sim_pin_verified": s.pin_verified,
        "lte_sim_pin_tries_left": s.pin_retries,
    }
    for name, value in (("mcc", s.mcc), ("mnc", s.mnc)):
        if value and value.isascii() and value.isdigit() and 2 <= len(value) <= 3:
            fields["lte_sim_" + name] = int(value)
    if s.usage_period:
        fields.update(lte_rxbytes=str(s.rx), lte_txbytes=str(s.tx))
    if s.saving is not None:
        fields["lte_saving"] = "1" if s.saving else "0"
    if s.registered:
        mode = {"EDGE": "GSM", "GPRS": "GSM", "UMTS": "WCDMA", "HSPA": "WCDMA", "HSPA+": "WCDMA"}.get(
            s.rat, s.rat
        )
        fields.update(
            lte_mode=mode,
            lte_rat=mode,
            lte_radio_mode=mode,
            lte_networkoperator=s.operator,
            lte_band=s.band,
        )
        if s.bars is not None and 0 <= s.bars < len(SIGNALS):
            fields["lte_signal"] = SIGNALS[s.bars]
        for name in ("rsrp", "rsrq", "rssi"):
            value = getattr(s, name)
            if value is not None:
                fields["lte_" + name] = str(round(value))
        # LTE SNR is available to the console but omitted by the original MCA script.
        if s.rat == "HDR" and s.sinr is not None:
            fields["lte_sinr"] = str(s.sinr)
    if ready:
        fields["lte_ip"] = s.ip
        if s.failover:
            fields["lte_failover"] = True
    return {k: v for k, v in fields.items() if v is not None and v != ""}


def preview_fields(s):
    """Local preview only. The controller receives the original LTE fields."""
    fields = lte_fields(s)
    for key in ("lte_imei", "lte_iccid", "lte_ip", "lte_apn"):
        fields.pop(key, None)
    return fields


class Payload:
    def build(self, agent, url, notification=None):
        lan, mac = agent.lan, agent.mac
        identity = {
            "model": MODEL,
            "model_display": "U-LTE Pro",
            "version": agent.firmware,
            "board_rev": 11,
            "serial": mac.replace(":", "").upper(),
            "mac": mac,
            "hostname": agent.hostname,
            "default": not agent.adopted,
            "inform_url": url,
            "inform_min_interval": 10,
            "time": int(time.time()),
            # Old snapshots only contain tunnel keys. Request a complete configuration once on migration.
            "cfgversion": agent.state.get("applied", "?")
            if "settings" in agent.state and not agent.needs_credentials
            else "?",
            "ip": lan.ip,
            # This agent is an L3 inform endpoint. The port's physical subnet remains in if_table.
            "netmask": "255.255.255.255",
            "gateway_ip": lan.gateway,
            "state": 2 if agent.adopted else 1,
            "uptime": agent.uptime,
            "isolated": False,
            "locating": agent.locating,
        }
        # mcad includes LTE fields before branching to notification or stats.
        # The ULTEPEU adoption wizard needs IMEI and ICCID even when default=true.
        radio = lte_fields(agent.radio)
        if notification is not None:
            return {
                **identity,
                **radio,
                "inform_as_notif": True,
                "notif_reason": "event",
                "notif_payload": notification,
            }
        started = time.monotonic_ns()
        host = agent.host_stats.sample(identity["uptime"])
        stats = host["interface"]
        mask = str(lan.network.netmask)
        result = {
            **identity,
            "if_table": [
                {"name": "br0", "mac": mac, "ip": lan.ip, "netmask": mask, "up": True, **stats}
            ],
            "port_table": [
                {
                    "port_idx": 1,
                    "name": "Port 1",
                    "media": "GE",
                    "up": True,
                    "is_uplink": True,
                    "enable": True,
                    **stats,
                }
            ],
            "sys_stats": host["sys_stats"],
            "system-stats": host["system-stats"],
            **radio,
        }
        # mcad measures collection time separately from the controller's heartbeat.
        elapsed = (time.monotonic_ns() - started) // 1_000_000
        result.update(time_ms=elapsed, stats_inform_interval=(elapsed + 999) // 1000)
        return result
