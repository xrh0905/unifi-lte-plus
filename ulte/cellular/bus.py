"""Small asynchronous system bus adapter. Never auto-start a service or log its payloads."""

import asyncio
from contextlib import suppress

from dbus_fast import BusType, DBusFastError, Message, MessageFlag, MessageType, unpack_variants
from dbus_fast.aio import MessageBus

DBUS = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
MM = "org.freedesktop.ModemManager1"
MM_PATH = "/org/freedesktop/ModemManager1"
MODEM = MM + ".Modem"
SIGNAL = MODEM + ".Signal"
NM = "org.freedesktop.NetworkManager"
NM_PATH = "/org/freedesktop/NetworkManager"
DEVICE = NM + ".Device"


class Unavailable(Exception):
    """An allow-listed reason, safe to return to the console."""


class Bus:
    def __init__(self):
        self.connection = None
        self.changed = asyncio.Event()

    async def open(self):
        if self.connection and self.connection.connected:
            return
        await self.close()
        try:
            self.connection = MessageBus(bus_type=BusType.SYSTEM)
            try:
                await self.connection.connect()
            except BaseException:
                # During authentication dbus-fast has not attached its socket
                # reader yet. disconnect() alone cannot finish that handshake.
                bus, self.connection = self.connection, None
                bus.disconnect()
                bus._finalize(None)
                raise
            self.connection.add_message_handler(self._signal)
            # Never subscribe to SMS, voice or arbitrary device property payloads.
            for service, path, watch in (
                (MM, MM_PATH, (MODEM, SIGNAL, MODEM + ".Modem3gpp", MM + ".Sim", MM + ".Bearer")),
                (NM, NM_PATH, (DEVICE, NM + ".Connection.Active", NM + ".IP4Config")),
            ):
                for match in (
                    f"sender='{DBUS}',interface='{DBUS}',member='NameOwnerChanged',arg0='{service}'",
                    *(
                        f"sender='{service}',path_namespace='{path}',interface='{DBUS}.Properties',"
                        f"member='PropertiesChanged',arg0='{iface}'"
                        for iface in watch
                    ),
                    f"sender='{service}',path='{path}',interface='{DBUS}.ObjectManager',member='InterfacesRemoved'",
                    f"sender='{service}',path='{path}',interface='{DBUS}.ObjectManager',member='InterfacesAdded',arg0path='{path}/Modem/'",
                ):
                    await self.call(DBUS, DBUS_PATH, DBUS, "AddMatch", "s", ["type='signal'," + match])
        except (OSError, EOFError, DBusFastError, Unavailable):
            await self.close()
            raise Unavailable("bus_unavailable") from None

    def _signal(self, message):
        # A signal is only an invalidation hint. Never publish or act on its contents.
        if message.message_type != MessageType.SIGNAL:
            return
        if message.member != "PropertiesChanged" or message.body[0] in {
            MODEM,
            SIGNAL,
            MODEM + ".Modem3gpp",
            MM + ".Sim",
            MM + ".Bearer",
            DEVICE,
            NM + ".Connection.Active",
            NM + ".IP4Config",
        }:
            self.changed.set()

    async def call(self, owner, path, interface, method, signature="", body=None):
        if not self.connection or not self.connection.connected:
            raise Unavailable("bus_unavailable")
        try:
            msg = await self.connection.call(
                Message(
                    destination=owner,
                    path=path,
                    interface=interface,
                    member=method,
                    signature=signature,
                    body=body or [],
                    flags=MessageFlag.NO_AUTOSTART,
                )
            )
        except (OSError, EOFError, DBusFastError):
            raise Unavailable("bus_unavailable") from None
        if msg.message_type == MessageType.ERROR:
            name = msg.error_name.rsplit(".", 1)[-1]
            if name in ("NameHasNoOwner", "ServiceUnknown"):
                code = "service_missing"
            elif name in ("AccessDenied", "NotAuthorized", "Unauthorized", "PermissionDenied"):
                code = "permission_denied"
            elif name in ("UnknownObject", "UnknownInterface"):
                code = "device_changed"
            elif name in ("IncorrectPassword", "SimPuk"):
                code = "pin_rejected"
            elif name in ("NoReply", "Timeout"):
                code = "timeout"
            else:
                code = "request_failed"
            raise Unavailable(code)
        return unpack_variants(msg.body)

    async def owner(self, service):
        # Address subsequent calls to this unique bus name. Object paths can be
        # reused by a restarted daemon, including between a check and a command.
        try:
            [name] = await self.call(DBUS, DBUS_PATH, DBUS, "GetNameOwner", "s", [service])
        except Unavailable as exc:
            if exc.args[0] != "service_missing":
                raise
            if service == NM:
                return None
            raise Unavailable("mm_missing") from None
        return name

    async def properties(self, owner, path, interface):
        [values] = await self.call(owner, path, DBUS + ".Properties", "GetAll", "s", [interface])
        return values

    async def close(self):
        bus, self.connection = self.connection, None
        if bus:
            bus.disconnect()
            with suppress(OSError, EOFError, DBusFastError, TimeoutError):
                await asyncio.wait_for(bus.wait_for_disconnect(), 1)
