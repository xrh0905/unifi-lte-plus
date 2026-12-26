"""Observed MM bearer bytes. Per-SIM calendar periods are local estimates, never carrier bills."""

import hashlib
import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta

from ..store import save


def cycle(timestamp, startday=1):
    """Most recent local billing date. Match mktime normalization of short months."""
    day = datetime.fromtimestamp(timestamp).date()
    month = day.replace(day=1)
    while True:
        beginning = month + timedelta(days=startday - 1)
        if beginning <= day:
            return beginning
        month = (month - timedelta(days=1)).replace(day=1)


class Meter:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.cards = json.loads(path.read_text()) if path.exists() else {}
        self.startday = 1

    def apply(self, observation):
        # A timed-out to_thread call may still be completing an atomic write.
        with self._lock:
            return self._apply(observation)

    def _apply(self, observation):
        s = observation.radio
        if not s.iccid or s.sim != "ready" or (s.bearer and not observation.stats):
            return s
        key = hashlib.sha256(s.iccid.encode()).hexdigest()
        old = self.cards.get(key)
        start_date = cycle(s.timestamp, self.startday)
        if old:
            previous = date.fromisoformat(old["cycle"])
            if previous > datetime.fromtimestamp(s.timestamp).date():
                # Clock rollback: wait for reliable time instead of opening an old cycle.
                return s
            start_date = max(start_date, previous)
        period = start_date.isoformat()
        item = old if old and old["cycle"] == period else None
        if observation.stats:
            start, rx, tx = observation.stats
            serial = f"{start}/{observation.target.mm}/{observation.bearer}"
            same = old and old["session"] == serial
            counts = {"cycle": period, "session": serial, "rx": rx, "tx": tx}
            for which, value in (("rx", rx), ("tx", tx)):
                if same:
                    # Rebaseline a reset counter independently. Do not replay old traffic.
                    delta = max(0, value - old[which])
                elif datetime.fromtimestamp(start).date() < start_date:
                    # Previously unseen bearer spanning the boundary has no baseline.
                    delta = 0
                else:
                    delta = value
                counts["total_" + which] = (item["total_" + which] if item else 0) + delta
            if counts != old:
                save(self.path, {**self.cards, key: counts})
                self.cards[key] = counts
            item = counts
            s = replace(s, session_start=start, session_rx=rx, session_tx=tx)
        if not item:
            return s
        return replace(
            s, usage_period=period, cycle_start=period, rx=item["total_rx"], tx=item["total_tx"]
        )
