"""Private state, atomic writes, and a bounded journal of structured events."""

import json
import os
import tempfile
import time
from collections import deque
from pathlib import Path

ROOT = Path(".local")


def atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def save(path, obj):
    atomic(path, json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=2).encode())


class Journal:
    def __init__(self):
        self.entries = deque(maxlen=100)
        self.revision = 0

    def record(self, component, message):
        self.revision += 1
        self.entries.appendleft({"time": int(time.time()), "component": component, "message": message})
        print(f"[{component}] {message}", flush=True)
