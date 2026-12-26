"""Translate observed modem state into the small, allow-listed ULTE event vocabulary."""

import hashlib
import json
import re
import time
from typing import NamedTuple

from .firmware import cutoff, state, transition
from .modem import Snapshot

MAX_PENDING = 32
MAX_AGE = 15 * 60


class Limit(NamedTuple):
    amount: int
    label: str
    event: str


def limits(settings) -> list[Limit]:
    """Notify at whole-byte crossings below the adjusted cutoff. Cutoff wins ties."""
    soft, hard = settings.get("soft", 0), settings.get("hard", 0)
    if settings.get("enabled") is False or settings.get("profile_enabled") is False:
        return []
    stop = cutoff(hard)
    steps = {}
    # The usage branch of uiwwand_event.sh requires both keys, including explicit zero.
    if "soft" in settings and "hard" in settings:
        for p in settings.get("thresholds", [])[:8]:
            n = soft * p // 100
            if 0 < p < 100 and 0 < n and (not stop or n < stop):
                steps[n] = Limit(n, f"提醒 {p}%", "EVT_LTE_Threshold")
        if soft > 0 and (not stop or soft < stop):
            steps[soft] = Limit(soft, "达到提醒值", "EVT_LTE_HardLimitUsed")
        if 0 <= soft < stop:
            middle = (soft + stop) // 2
            if soft < middle < stop:
                steps[middle] = Limit(middle, "超额区间中点", "EVT_LTE_HardLimitUsed")
    if stop > 0:
        steps[stop] = Limit(stop, "达到用量上限", "EVT_LTE_HardLimitCutoff")
    return [steps[k] for k in sorted(steps)]


def display(n):
    """Firmware uses binary units, a decimal prefix label and truncation to tenths."""
    if n < 1024:
        return f"{n} B"
    for i, unit in enumerate(("KB", "MB", "GB", "TB"), start=1):
        value = n * 10 // 1024**i
        if value < 10000 or unit == "TB":
            return f"{value // 10}.{value % 10} {unit}"


def usage_payload(step, used, settings):
    soft = max(0, settings.get("soft", 0))
    data = {"event_string": step.event, "softlimit": display(soft)}
    if step.event == "EVT_LTE_Threshold":
        data["used"] = display(used)
    else:
        data["excess"] = display(max(0, used - soft))
        if step.event == "EVT_LTE_HardLimitUsed":
            data["hard_data_left"] = display(max(0, settings["hard"] - used))
    return data


def sim_notice(old: Snapshot, new: Snapshot):
    """Only report a PIN result that agrees with the same SIM's lock readback."""
    check = new.pin_check
    if (
        check is not None
        and old.pin_check != check
        and old.sim == "pin"
        and old.generation == new.generation
        and old.iccid
        and new.iccid == old.iccid
        and type(check.remaining) is int
        and 0 <= check.remaining <= 255
        and (
            (check.valid is True and new.sim == "ready")
            or (check.valid is False and new.sim == "pin" and new.retries == check.remaining)
            or (check.valid is False and new.sim == "puk" and check.remaining == 0)
        )
    ):
        return "PIN 验证通过" if check.valid else "PIN 验证失败", {
            "event_string": "EVT_LTE_PinVerified",
            "valid": "1" if check.valid else "0",
            "retries": str(check.remaining),
        }
    if (
        new.sim_incompatible is True
        and old.sim_incompatible is not True
        and re.fullmatch("[0-9]{3}", new.mcc or "")
        and re.fullmatch("[0-9]{2,3}", new.mnc or "")
    ):
        return "SIM 不兼容", {
            "event_string": "EVT_LTE_SimIncompatible",
            "mcc": new.mcc,
            "mnc": new.mnc,
        }
    return None


class Reports:
    """Store the deduplication mark and pending alerts in the same atomic adoption file."""

    def __init__(self, state, journal, clock=time.time):
        self.state = state
        self.queue = state.setdefault("pending", [])
        self.journal, self.clock = journal, clock
        self.retry_at = 0
        self.attempts = 0
        self.error = ""

    def public(self, snapshot, settings):
        used = snapshot.rx + snapshot.tx
        steps = limits(settings)
        high = self.state.get("high", 0)
        current = next((s for s in reversed(steps) if used >= s.amount), None)
        upcoming = next((s for s in steps if s.amount > max(high, used)), None)
        return {
            "current": current.label if current and snapshot.usage_period else None,
            "next": upcoming._asdict()
            if upcoming and snapshot.connected and snapshot.usage_period
            else None,
            "pending": len(self.queue),
            "acknowledged": self.state.get("acknowledged", 0),
            "last": self.state.get("last"),
            "dropped": self.state.get("dropped", 0),
            "error": self.error,
        }

    def _drop(self, index, reason):
        item = self.queue.pop(index)
        self.state["dropped"] = self.state.get("dropped", 0) + 1
        self.journal.record("LTE", f"{item['label']} · {reason}")
        if index == 0:
            self._clear_retry()

    def _clear_retry(self):
        self.retry_at = self.attempts = 0
        self.error = ""

    def _push(self, label, payload):
        if len(self.queue) >= MAX_PENDING:
            # Preserve scarce usage alerts over bursts of connection changes.
            index = next((i for i, p in enumerate(self.queue) if "event" in p["payload"]), 0)
            self._drop(index, "队列已满")
        self.queue.append({"time": int(self.clock()), "label": label, "payload": payload})
        self.journal.record("LTE", f"{label} · 等待上报")

    def observe(self, old: Snapshot | None, new: Snapshot, settings):
        """Initial observations and policy changes establish a baseline, never replay a bill."""
        steps = limits(settings)
        changed = False
        usage = None
        if new.iccid:
            binding = hashlib.sha256(
                json.dumps((new.source, new.device, new.iccid)).encode()
            ).hexdigest()
        else:
            binding = self.state.get("binding")
        if (binding and binding != self.state.get("binding")) or (
            new.sim == "absent" and (old is None or old.sim != "absent")
        ):
            if new.iccid and binding != self.state.get("binding"):
                # A replacement card establishes its own baseline, even if already connected.
                old = None
            while self.queue:
                self._drop(0, "模组或 SIM 已变更")
            self.state["binding"] = binding
            changed = True
        if new.sim == "ready" and new.usage_period:
            identity = (
                new.source,
                new.device,
                new.iccid,
                new.usage_period,
                steps,
                settings.get("hard"),
            )
            scope = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            used = new.rx + new.tx
            current = next((s for s in reversed(steps) if used >= s.amount), None)
            if scope != self.state.get("scope"):
                for i in reversed(range(len(self.queue))):
                    payload = self.queue[i]["payload"]
                    if "softlimit" in payload or payload.get("event", "").startswith(
                        "EVENT_DATA_LIMIT_"
                    ):
                        self._drop(i, "用量配置或账期已变更")
                self.state.update(scope=scope, high=current.amount if current else 0)
                changed = True
            elif (
                current
                and current.amount > self.state["high"]
                and (
                    current.event != "EVT_LTE_HardLimitCutoff"
                    or (new.scene == "quota" and not new.connected)
                )
            ):
                # The modem must confirm the cutoff before we announce a suspended session.
                self.state["high"] = current.amount
                if old is not None:
                    usage = (current.label, usage_payload(current, used, settings))
                changed = True
        if old is not None and (notice := sim_notice(old, new)):
            self._push(*notice)
            changed = True
        if old is not None and (edge := transition(old, new)):
            event, status = edge
            self._push(
                event,
                {
                    "event_string": "EVT_LTE_Event",
                    "event": "EVENT_" + event,
                    "state": "STATE_" + status,
                },
            )
            changed = True
        if usage:
            self._push(*usage)
        return changed

    def connectivity(self, snapshot):
        """Called only on an explicit, interface-bound positive check or its Mock equivalent."""
        if snapshot.connected and snapshot.reachable is True:
            self._push(
                "CONNECTIVITY_DETECTED",
                {
                    "event_string": "EVT_LTE_Event",
                    "event": "EVENT_CONNECTIVITY_DETECTED",
                    "state": state(snapshot),
                },
            )
            return True
        return False

    def expire(self):
        dropped = False
        while self.queue and self.queue[0]["time"] <= self.clock() - MAX_AGE:
            self._drop(0, "上报已过期")
            dropped = True
        return dropped

    def failed(self, item, reason):
        if self.queue and self.queue[0] is item:
            self.attempts = min(self.attempts + 1, 6)
            delay = min(60, 2**self.attempts)
            self.retry_at = time.monotonic() + delay
            self.error = reason
            self.journal.record("LTE", f"{item['label']} · {reason} · {delay} 秒后重试")

    def acknowledge(self, item):
        if self.queue and self.queue[0] is item:
            self.queue.pop(0)
            self._clear_retry()
            self.state["last"] = {
                "time": int(self.clock()),
                "label": item["label"],
                "event": item["payload"]["event_string"],
            }
            self.state["acknowledged"] = self.state.get("acknowledged", 0) + 1
            self.journal.record("LTE", f"{item['label']} · 控制器已应答")
