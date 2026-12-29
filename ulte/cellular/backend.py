"""SIM7600 control and readback. Explicitly enabled data policy, no PIN replay or Mock fallback."""

import asyncio
import hmac
import re
import secrets
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import replace

from ..firmware import Activity, cutoff
from ..modem import PinCheck, Result
from .bus import MM, SIGNAL, Bus, Unavailable
from .connection import Profile, activate, deactivate, verify_profile
from .reader import missing, observe
from .usage import Meter

POLL = 5
READ_TIMEOUT = 5
ACTION_TIMEOUT = 55


class Sim7600:
    def __init__(
        self,
        uid=None,
        *,
        control=False,
        managed_data=False,
        signal_interval=0,
        usage_file=None,
        bus=None,
    ):
        if (control or managed_data) and not uid:
            raise ValueError("A device UID is required for control")
        self.uid, self.control = uid, control
        self.managed_data = managed_data
        self._policy = None
        self._binding = None
        self._credentials = ("", "")
        self._active_profile = None
        self._activity = Activity()
        self._saving_policy = {}
        self._paused = False
        self._limit = 0
        self._retry_at = self._failures = 0
        self.policy_error = None
        self.interval = signal_interval
        self.bus = bus or Bus()
        self.meter = Meter(usage_file) if usage_file else None
        self._equipment = None
        self._owned = None
        self._signal_target = None
        self._signal_attempt = None
        self.last_read = None
        self._sample = missing("initializing")
        self._listeners = set()
        self._results = OrderedDict()
        self._lock = asyncio.Lock()
        self._nonce = secrets.token_hex(16)
        self._pin_key = secrets.token_bytes(32)
        self._last_pin = None
        self.busy = False
        self.last = None

    def read(self):
        return self._sample.radio

    def shaping(self):
        """Only request shaping for our own live bearer. Limits are in bytes."""
        s = self.read()
        policy = self._saving_policy
        if (
            not policy
            or not s.owned
            or not s.connected
            or self._identity(self._sample.target) != self._binding
        ):
            return {}, []
        triggers = []
        if s.usage_period and 0 < policy["monthly"] <= s.rx + s.tx:
            triggers.append("monthly")
        if self._activity.exceeds(policy["activity"]):
            triggers.append("activity")
        return policy if triggers else {}, triggers

    def confirm_saving(self, active):
        """Publish kernel readback without counting another modem sample."""
        s = self.read()
        if s.saving != active:
            self._sample = replace(self._sample, radio=replace(s, saving=active))
            for sink in tuple(self._listeners):
                sink(self.read())

    def subscribe(self, sink):
        self._listeners.add(sink)
        return lambda: self._listeners.discard(sink)

    def result(self, request_id):
        return self._results.get(request_id)

    def _publish(self, sample, pin_check=None):
        self.last_read = sample.radio.timestamp
        previous = self._sample
        old = previous.radio
        new = sample.radio
        changed = previous.session != sample.session
        owned = bool(self._owned and sample.target and self._owned == (sample.target.nm, sample.active))
        # The first reading is a baseline. A rebind, missing sample or counter
        # reset must never turn stale traffic into an active failover.
        if (
            not owned
            or not new.connected
            or changed
            or not previous.stats
            or not sample.stats
            or previous.stats[0] != sample.stats[0]
            or not old.owned
            or sample.stats[2] < previous.stats[2]
        ):
            self._activity = Activity()
        else:
            self._activity.update(
                time.monotonic(),
                sample.stats[2] - previous.stats[2],
                max(0, sample.stats[1] - previous.stats[1]),
            )
        saving = None
        if self.managed_data:
            saving = bool(
                old.saving
                and not changed
                and owned
                and new.connected
                and (new.interface, new.ip) == (old.interface, old.ip)
            )
        new = replace(new, failover=self._activity.active, saving=saving)
        if changed or (new.sim, new.retries, new.registration) != (
            old.sim,
            old.retries,
            old.registration,
        ):
            self._nonce = secrets.token_hex(16)
        new = replace(new, generation=old.generation + int(changed), owned=owned, pin_check=pin_check)
        if replace(new, timestamp=old.timestamp) == old:
            new = old
        elif not changed and new.timestamp < old.timestamp:
            new = replace(new, timestamp=old.timestamp)
        self._sample = replace(sample, radio=new)
        if new != old:
            for sink in tuple(self._listeners):
                sink(new)

    async def _read(self):
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                sample = await observe(self.bus, self.uid)
                t = sample.target
                if self._equipment and t.equipment != self._equipment:
                    return missing("device_changed")
                if t.equipment:
                    self.uid, self._equipment = t.uid, t.equipment
                if self.meter:
                    radio = await asyncio.to_thread(self.meter.apply, sample)
                    sample = replace(sample, radio=radio)
                return sample
        except Unavailable as exc:
            return missing(exc.args[0])
        except TimeoutError:
            return missing("timeout")
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            return missing("invalid_readback")

    async def _refresh(self):
        sample = await self._read()
        if self._owned and (
            not sample.target
            or sample.target != self._sample.target
            or self._owned != (sample.target.nm, sample.active)
        ):
            await self._release()
        if self._limited(sample):
            # Deactivate only a connection created by this agent. Wait for
            # BOTH managers to agree before reporting the suspended state.
            if self._owned:
                await self._release()
                sample = await self._read()
            if (
                self._limited(sample)
                and not sample.radio.bearer
                and sample.active == "/"
                and sample.nm_state == 30
            ):
                sample = replace(sample, radio=replace(sample.radio, scene="quota"))
        self._publish(sample)
        return self._sample

    def _limited(self, sample):
        s = sample.radio
        return bool(
            self._limit
            and self._binding
            and self._identity(sample.target) == self._binding
            and s.usage_period
            and s.rx + s.tx >= self._limit
        )

    async def refresh(self):
        async with self._lock:
            return (await self._refresh()).radio

    async def _signals(self, sample):
        t = sample.target
        if not t or not self.interval or sample.signal_rate != 0 or not sample.radio.enabled:
            return
        key = (t.mm, t.modem)
        if self._signal_target == key or self._signal_attempt == key:
            return
        # An explicit opt-in only starts an idle sampler. Never replace another client's rate.
        self._signal_attempt = key
        with suppress(Unavailable, TimeoutError):
            async with asyncio.timeout(5):
                await self.bus.call(*key, SIGNAL, "Setup", "u", [self.interval])
                self._signal_target = key

    async def monitor(self):
        while True:
            self.bus.changed.clear()
            async with self._lock:
                sample = await self._refresh()
                await self._signals(sample)
                await self._reconcile()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.bus.changed.wait(), POLL)
            await asyncio.sleep(0.15)

    @staticmethod
    def _identity(target):
        if target and target.equipment and target.iccid:
            return target.uid, target.equipment, target.iccid

    async def _reconcile(self):
        """Called with the modem lock held. Do not redial an applied profile or bypass backoff."""
        profile = self._policy
        before = self._sample
        if (
            not self.managed_data
            or profile is None
            or self._paused
            or self._limited(before)
            or self._identity(before.target) != self._binding
            or time.monotonic() < self._retry_at
        ):
            return
        s = before.radio
        if self._owned and profile == self._active_profile:
            return
        if not s.registered or not s.managed or s.sim != "ready":
            return
        if s.registration != "home" and not profile.roaming:
            self.policy_error = "roaming_blocked"
            return
        if not self._owned and (s.bearer or before.active != "/" or before.nm_state != 30):
            self.policy_error = "session_in_use"
            return
        self.busy = True
        try:
            async with asyncio.timeout(ACTION_TIMEOUT):
                if self._owned:
                    if await self._disconnect(before) != "ok":
                        raise Unavailable("unconfirmed")
                    before = self._sample
                if self._identity(before.target) != self._binding:
                    raise Unavailable("device_changed")
                await self._connect(before, profile)
                self._active_profile = profile
                self._failures = 0
                self.policy_error = None
        except (Unavailable, TimeoutError) as exc:
            self.policy_error = exc.args[0] if isinstance(exc, Unavailable) else "timeout"
            self._failures = min(6, self._failures + 1)
            self._retry_at = time.monotonic() + min(300, 5 * 2**self._failures)
            await self._release()
            await self.bus.close()
            await self._refresh()
        finally:
            self.busy = False

    def _set_policy(self, profile):
        if self._policy != profile:
            self._policy = profile
            self._paused = False
            self._retry_at = self._failures = 0
            self.policy_error = None
            self.bus.changed.set()

    def profile_credentials(self, username="", password=""):
        # Persistent state records presence flags only. A cold start requests
        # a fresh controller configuration when authentication is required.
        if self.managed_data:
            self._credentials = (username, password)

    async def controller_profile(self, settings, username, password):
        """Try a one-shot profile on this SIM. A new setparam supersedes it."""
        if not self.managed_data or not self._binding or self.busy:
            return "not_ready"
        try:
            profile = Profile(
                settings["apn"], settings["roaming"], username, password, settings["auth"]
            )
        except ValueError:
            return "invalid"
        async with self._lock:
            before = await self._refresh()
            if (
                self._identity(before.target) != self._binding
                or self._limited(before)
                or self._policy is None
                or self._paused
                or not before.radio.registered
                or (before.radio.bearer and not before.radio.owned)
            ):
                return "not_ready"
            if before.radio.registration != "home" and not profile.roaming:
                return "roaming_blocked"
            previous = self._policy
            self._set_policy(profile)
            await self._reconcile()
            state = self.read()
            if (
                state.owned
                and state.connected
                and self._active_profile == profile
                and state.apn == profile.apn
                and state.allow_roaming is profile.roaming
            ):
                return "ok"
            outcome = self.policy_error or "unconfirmed"
            self._set_policy(previous)
            return outcome

    async def configure(self, settings):
        # GPIO 1 and 9 are properties of the original appliance. Accept and
        # ignore both switches on SIM7600. Never synthesize GPIO telemetry.
        if self.busy:
            return None
        async with self._lock:
            if self.meter is not None:
                self.meter.startday = settings.get("startday", 1)
            sample = await self._refresh()
            state = sample.radio
            disabled = settings.get("enabled") is False or settings.get("profile_enabled") is False
            if self.managed_data and (not settings or disabled):
                self._set_policy(None)
                self._saving_policy = {}
                self._credentials = ("", "")
                self._limit = 0
                if not settings:
                    self._binding = None
                if self._owned:
                    await self._release()
                    state = (await self._refresh()).radio
                return state if not state.bearer and self._sample.target else None
            if not settings:
                return state if sample.target else None
            saving = {
                "monthly": settings.get("monthly_limit", 0),
                "activity": settings.get("activity_limit", 0),
                "tx": settings.get("throttle_tx", 0),
                "rx": settings.get("throttle_rx", 0),
            }
            if (
                disabled
                or settings.get("unparsed")
                or (
                    any(saving.values()) and not (self.managed_data and settings.get("profile_enabled"))
                )
                or (saving["monthly"] and not self.meter)
                or (
                    any(settings.get(k) for k in ("username_configured", "password_configured"))
                    and (
                        not self.managed_data
                        or not settings.get("profile_enabled")
                        or tuple(map(bool, self._credentials))
                        != (
                            bool(settings.get("username_configured")),
                            bool(settings.get("password_configured")),
                        )
                    )
                )
                or (
                    not self.managed_data
                    and settings.get("auth") not in (None, "", "NONE", state.auth_type)
                )
                or (settings.get("pin_requested") and not (state.pin_lock and state.pin_verified))
                or (settings.get("startday", 1) != 1 and not self.meter)
                or (
                    settings.get("hard", 0) > 0
                    and not (self.managed_data and self.meter and settings.get("profile_enabled"))
                )
            ):
                self._set_policy(None)
                return None
            # e612 ubntbox 0x46b34a..0x46b602 includes roaming-allowed only
            # when an APN was specified. Automatic selection stays home-only.
            apn = settings.get("apn", "")
            if self.managed_data and settings.get("profile_enabled"):
                identity = self._identity(sample.target)
                if not identity or (self._binding and self._binding != identity):
                    self.policy_error = "device_changed"
                    return None
                self._binding = identity
                try:
                    credentials = self._credentials if settings.get("username_configured") else ("", "")
                    profile = Profile(
                        apn,
                        settings.get("roaming", True) if apn else False,
                        *credentials,
                        settings.get("auth", "") if apn else "",
                    )
                except ValueError:
                    self._set_policy(None)
                    return None
                self._set_policy(profile)
                self._saving_policy = saving if saving["tx"] or saving["rx"] else {}
                limit = cutoff(settings.get("hard", 0))
                if limit != self._limit:
                    self._limit = limit
                    state = (await self._refresh()).radio
                    self.bus.changed.set()
                if state.scene == "quota":
                    return state
                if not state.owned or not state.connected or profile != self._active_profile:
                    return None
            else:
                self._saving_policy = {}
            if not sample.target or not state.enabled:
                return None
            if (self._limit or settings.get("soft", 0) or saving["monthly"]) and not state.usage_period:
                return None
            if saving["activity"] and not self._sample.stats:
                return None
            if apn and (
                apn != state.apn
                or ("roaming" in settings and settings["roaming"] is not state.allow_roaming)
            ):
                return None
            return state

    def _actions(self, *, controller=False):
        o, s = self._sample, self.read()
        t = o.target
        if (
            not (self.control or (controller and self.managed_data))
            or not t
            or not t.iccid
            or not t.equipment
            or t.sim == "/"
        ):
            return []
        if s.owned:
            return ["disconnect"]
        if s.sim == "pin" and s.retries and s.retries > 0:
            return ["unlock"]
        if (
            s.registered
            and s.managed
            and not s.bearer
            and o.nm_state == 30
            and o.active == "/"
            and not self._limited(o)
        ):
            return ["connect"]
        return []

    def controls(self):
        return {
            "enabled": self.control,
            "managed_data": self.managed_data,
            "policy_active": self._policy is not None,
            "policy_paused": self._paused,
            "policy_error": self.policy_error,
            "busy": self.busy,
            "rate": self._sample.signal_rate,
            "age": max(0, int(time.time() - self.last_read)) if self.last_read else None,
            "actions": [] if self.busy else self._actions(),
            "id": self._nonce if self.control and not self.busy else None,
        }

    async def controller_pin(self, pin):
        """The controller can verify a locked card without a separate WebUI action."""
        if self.busy or "unlock" not in self._actions(controller=True):
            return "not_ready"
        t = self._sample.target
        # Match retransmissions without logging, saving, or caching plaintext PINs.
        tag = hmac.digest(self._pin_key, (t.iccid + "/" + pin).encode(), "sha256")
        if tag == self._last_pin:
            return "duplicate"
        self._last_pin = tag
        try:
            result = await self._command("unlock", {"pin": pin}, self._nonce, controller=True)
        except ValueError:
            return "unconfirmed"
        if result.outcome == "ok":
            self._last_pin = None
        return result.outcome

    async def _unlock(self, before, pin):
        t = before.target
        error = None
        try:
            await self.bus.call(t.mm, t.sim, MM + ".Sim", "SendPin", "s", [pin])
        except Unavailable as exc:
            error = exc.args[0]
        # Never retry SendPin. Only an explicit result AND matching lock readback can
        # produce the corresponding event. A response lost in transit stays uncertain.
        for _ in range(8):
            after = await self._read()
            s = after.radio
            if after.target != t:
                self._publish(after)
                return "unconfirmed"
            valid = not error and s.sim == "ready"
            rejected = error == "pin_rejected" and (
                (s.sim == "pin" and s.retries is not None and s.retries < before.radio.retries)
                or s.sim == "puk"
            )
            if valid or rejected:
                left = 0 if s.sim == "puk" else after.radio.pin_retries
                self._publish(after, PinCheck(valid, left) if left is not None else None)
                return "ok" if valid else "pin_rejected"
            if error and error != "pin_rejected":
                break
            await asyncio.sleep(0.5)
        self._publish(after)
        return error if error and error != "pin_rejected" else "unconfirmed"

    async def _release(self):
        if self._owned:
            try:
                async with asyncio.timeout(5):
                    await deactivate(self.bus, self._owned)
            except (Unavailable, TimeoutError):
                # The NM activation was bound to the lifetime of this bus client.
                await self.bus.close()
            self._owned = None
            self._active_profile = None

    async def _connect(self, before, profile):
        self._owned = await activate(self.bus, before, profile)
        while True:
            after = await self._read()
            if after.target != before.target or after.active != self._owned[1]:
                raise Unavailable("unconfirmed")
            if after.radio.connected:
                if not await verify_profile(self.bus, after, profile):
                    raise Unavailable("profile_mismatch")
                self._publish(after)
                return "ok"
            self._publish(after)
            if after.nm_state in (30, 120) or after.radio.issue == "unsupported_protocol":
                raise Unavailable("request_failed")
            await asyncio.sleep(0.5)

    async def _disconnect(self, before):
        await self._release()
        while True:
            after = await self._refresh()
            if after.target != before.target:
                return "unconfirmed"
            if after.active == "/" and not after.radio.bearer and after.nm_state == 30:
                return "ok"
            await asyncio.sleep(0.5)

    async def command(self, action, value, request_id):
        if not self.control:
            raise ValueError("Control disabled")
        return await self._command(action, value, request_id, controller=False)

    async def _command(self, action, value, request_id, *, controller):
        if not isinstance(value, dict) or type(request_id) is not str:
            raise ValueError("Invalid request")
        async with self._lock:
            if previous := self.result(request_id):
                if previous.action != action:
                    raise ValueError("Mismatched request")
                return previous
            before = await self._refresh()
            if request_id != self._nonce or action not in self._actions(controller=controller):
                raise ValueError("Expired request")
            if action == "unlock":
                pin = value.get("pin")
                if (
                    set(value) != {"pin"}
                    or not isinstance(pin, str)
                    or not re.fullmatch("[0-9]{4,8}", pin)
                ):
                    raise ValueError("Invalid PIN")
            elif action == "connect":
                if set(value) - {"apn", "roaming", "username", "password"}:
                    raise ValueError("Invalid profile")
                if self._policy is not None:
                    if any(value.values()) or self._identity(before.target) != self._binding:
                        raise ValueError("Managed profile required")
                    profile = self._policy
                else:
                    profile = Profile(**value)
            elif value:
                raise ValueError("Unexpected parameters")
            # Consume before I/O. A process restart generates unrelated tokens.
            self.busy = True
            self._nonce = secrets.token_hex(16)
            try:
                async with asyncio.timeout(ACTION_TIMEOUT):
                    if action == "unlock":
                        outcome = await self._unlock(before, pin)
                    elif action == "connect":
                        outcome = await self._connect(before, profile)
                        if self._policy is not None:
                            self._active_profile = profile
                            self._paused = False
                            self.policy_error = None
                    else:
                        self._paused = self._policy is not None
                        outcome = await self._disconnect(before)
            except (Unavailable, TimeoutError) as exc:
                outcome = exc.args[0] if isinstance(exc, Unavailable) else "timeout"
                if action == "connect":
                    await self._release()
                    # Also dispose of late activations without a returned object path.
                    await self.bus.close()
                await self._refresh()
            finally:
                self.busy = False
            self.last = Result(action, outcome, self.read().generation)
            self._results[request_id] = self.last
            if len(self._results) > 128:
                self._results.popitem(last=False)
            return self.last

    async def close(self):
        async with self._lock:
            if self._signal_target:
                with suppress(Unavailable, TimeoutError):
                    async with asyncio.timeout(4):
                        await self.bus.open()
                        props = await self.bus.properties(*self._signal_target, SIGNAL)
                        if props.get("Rate") == self.interval:
                            await self.bus.call(*self._signal_target, SIGNAL, "Setup", "u", [0])
            await self._release()
            await self.bus.close()
