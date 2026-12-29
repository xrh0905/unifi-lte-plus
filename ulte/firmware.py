"""Small, pure ULTEPEU 7.0.110 compatibility rules. See docs/firmware.zh-CN.md."""

from collections import deque

SIGNALS = (
    "No signal strength (0)",
    "Very weak signal strength (1)",
    "Weak signal strength (2)",
    "Good signal strength (3)",
    "Strong signal strength (4)",
    "Very strong signal strength (5)",
)


def lte_bars(rsrp, rsrq):
    """uiwwand 0x40bf24. Equal thresholds belong to the lower bracket."""
    values = [
        sum(n > x for x in thresholds)
        for n, thresholds in (
            (rsrp, (-125, -115, -105, -95, -85)),
            (rsrq, (-125, -16, -13, -10, -7)),
        )
        if n is not None
    ]
    return max(values, default=None)


def state(s):
    """Project local scenes onto the smaller state vocabulary of uiwwand."""
    if s.scene in ("boot", "offline") or s.sim == "unknown":
        return "modem_init"
    if s.sim != "ready" or s.sim_incompatible:
        return "sim_activation"
    if s.scene == "quota" and not s.connected:
        return "data_limit"
    if s.connected:
        return "ready"
    if s.registered:
        return "connecting"
    return "searching"


# uiwwand transition matrix at 0x432730. Omitted cells are STATE_IGNORE.
TRANSITIONS = {
    "modem_init": {"MODEM_READY": "sim_activation"},
    "sim_activation": {"SIM_READY": "searching", "CONNECTED": "ready"},
    "searching": {"REGISTERED": "connecting", "CONNECTED": "ready"},
    "connecting": {"UNREGISTERED": "searching", "CONNECTED": "ready"},
    "ready": {"UNREGISTERED": "searching", "DISCONNECTED": "connecting"},
    "data_limit": {"DATA_LIMIT_CLEARED": "searching"},
}
for _name in ("sim_activation", "searching", "connecting", "ready", "data_limit"):
    TRANSITIONS[_name]["SIM_REMOVED"] = "sim_activation"
for _name in ("searching", "connecting", "ready"):
    TRANSITIONS[_name]["DATA_LIMIT_REACHED"] = "data_limit"


def transition(old, new):
    """Emit only a directly supported edge. Never fabricate intermediate observations."""
    start, end = state(old), state(new)
    if end == "modem_init":
        return None
    if new.sim == "absent" and old.sim not in ("unknown", "absent"):
        event = "SIM_REMOVED"
    elif start == end:
        return None
    elif start == "modem_init":
        event = "MODEM_READY"
    elif end == "sim_activation":
        return None
    elif end == "data_limit":
        event = "DATA_LIMIT_REACHED"
    elif start == "data_limit":
        event = "DATA_LIMIT_CLEARED"
    elif end == "ready":
        event = "CONNECTED"
    elif start == "sim_activation":
        event = "SIM_READY"
    elif end == "searching":
        event = "UNREGISTERED"
    elif start == "ready":
        event = "DISCONNECTED"
    else:
        event = "REGISTERED"
    target = TRANSITIONS[start].get(event)
    if target:
        return event, target.upper()
    return None


def cutoff(hard):
    """ubntbox reserves 100 MiB only above one GiB."""
    return hard - 100 * 1024**2 if hard > 1024**3 else max(0, hard)


class Activity:
    """uiwwand uses the sum of TX deltas in the last 60 seconds, with hysteresis."""

    def __init__(self):
        self.history = deque()
        self.total = 0
        self.active = False
        self.rx = self.tx = 0
        self._prior = 0
        self.saving = False

    def exceeds(self, limit):
        """uiwwand compares the prior activity total, before adding the latest deltas."""
        return 0 < limit < self._prior

    def update(self, now, delta_tx, delta_rx=0, activity_limit=0):
        while self.history and now - self.history[0][0] >= 60:
            self.total -= self.history.popleft()[1]
        if delta_tx > 0:
            self.history.append((now, delta_tx))
            self.total += delta_tx
        if self.total >= 8192:
            self.active = True
        elif self.total <= 4096:
            self.active = False
        self._prior = self.rx + self.tx
        self.saving = self.exceeds(activity_limit)
        if self.active:
            self.tx += delta_tx
            self.rx += delta_rx
        else:
            self.tx = self.rx = 0
        return self.active
