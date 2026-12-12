# SPDX-License-Identifier: GPL-2.0-only
"""BlueZ over D-Bus: the two BLE roles MTA needs.

No `bleak`, no extra Python packages: BlueZ's own D-Bus API is the interface
every Linux desktop already runs, and talking to it directly is what keeps
this project installable with nothing but a system Python.

The two roles are deliberately separate classes, because they are separate
BlueZ objects and because only one of them has a hard prerequisite:

* `Peripheral` — export a GATT application (`9955` with `9954` readable and
  `9953` writable) and advertise service `3331`. `GattManager1` and
  `LEAdvertisingManager1`.
* `Central` — scan for `3331`, connect, read `9954`, write `9953`.

Both talk in plain bytes; the MTA payloads live in `protocols.mta`, so this
module knows nothing about 互传联盟.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
GATT_MANAGER = "org.bluez.GattManager1"
ADV_MANAGER = "org.bluez.LEAdvertisingManager1"


def _dbus():
    """Import dbus lazily: `doctor` must run where it is not installed."""
    try:
        import dbus
        import dbus.service
        import dbus.mainloop.glib
    except ImportError as error:  # pragma: no cover - depends on the machine
        raise RuntimeError(
            "python3-dbus is needed for Bluetooth (install python3-dbus "
            "and python3-gi)") from error
    return dbus


def adapter_path() -> str:
    """The first BlueZ adapter, or raise with a useful message."""
    dbus = _dbus()
    bus = dbus.SystemBus()
    manager = dbus.Interface(bus.get_object(BLUEZ, "/"),
                             "org.freedesktop.DBus.ObjectManager")
    for path, interfaces in manager.GetManagedObjects().items():
        if ADAPTER_IFACE in interfaces:
            return str(path)
    raise RuntimeError("no Bluetooth adapter found")


def available() -> tuple[bool, str]:
    """Whether BLE is usable at all, as a reason string."""
    try:
        dbus = _dbus()
    except RuntimeError as error:
        return False, str(error)
    try:
        path = adapter_path()
    except Exception as error:  # noqa: BLE001 - no bus, no daemon, no adapter
        return False, f"no BlueZ adapter: {error}"
    try:
        bus = dbus.SystemBus()
        properties = dbus.Interface(bus.get_object(BLUEZ, path),
                                    "org.freedesktop.DBus.Properties")
        powered = bool(properties.Get(ADAPTER_IFACE, "Powered"))
        if not powered:
            return False, f"{path} is powered off"
        return True, f"{path} ready"
    except Exception as error:  # noqa: BLE001
        return False, f"could not query {path}: {error}"


@dataclass
class Peripheral:
    """The receiver's BLE side: a GATT server plus an advertisement."""

    device_name: str = "unidrop"
    service_uuid: str = ""
    status_uuid: str = ""
    p2p_uuid: str = ""
    #: Called when a sender reads the status characteristic.
    on_status_read: Callable[[], bytes] = lambda: b""
    #: Called with whatever a sender writes to the P2P characteristic.
    on_p2p_write: Callable[[bytes], None] = lambda _data: None
    path: str = "/org/unidrop/mta"
    _app: object | None = field(default=None, init=False)
    _advertisement: object | None = field(default=None, init=False)

    def advertise(self) -> None:
        """Register the GATT application and start advertising.

        Raises RuntimeError with the BlueZ error text on failure; the caller
        (`MtaProtocol.start`) turns that into a reason for the user.
        """
        dbus = _dbus()
        bus = dbus.SystemBus()
        adapter = adapter_path()

        peripheral = self

        class Characteristic(dbus.service.Object):
            def __init__(self, uuid, flags, read=None, write=None):
                super().__init__(bus, f"{peripheral.path}/char{uuid[4:8]}")
                self.uuid, self.flags = uuid, flags
                self._read, self._write = read, write
                self.notifying = False

            @dbus.service.method("org.freedesktop.DBus.Properties",
                                 in_signature="ss", out_signature="v")
            def Get(self, interface, name):
                return self.GetAll(interface)[name]

            @dbus.service.method("org.freedesktop.DBus.Properties",
                                 in_signature="s", out_signature="a{sv}")
            def GetAll(self, interface):
                value = self._read() if self._read else b""
                return {"UUID": dbus.String(self.uuid),
                        "Service": dbus.ObjectPath(peripheral.path + "/service"),
                        "Flags": dbus.Array(self.flags, signature="s"),
                        "Value": dbus.Array(value, signature="y"),
                        "Notifying": dbus.Boolean(self.notifying)}

            @dbus.service.method("org.bluez.GattCharacteristic1",
                                 in_signature="a{sv}", out_signature="ay")
            def ReadValue(self, options):
                return dbus.Array(self._read() if self._read else b"", signature="y")

            @dbus.service.method("org.bluez.GattCharacteristic1",
                                 in_signature="aya{sv}")
            def WriteValue(self, value, options):
                if self._write:
                    self._write(bytes(bytearray(value)))

            @dbus.service.method("org.bluez.GattCharacteristic1")
            def StartNotify(self):
                self.notifying = True

            @dbus.service.method("org.bluez.GattCharacteristic1")
            def StopNotify(self):
                self.notifying = False

        status = Characteristic(self.status_uuid, ["read"],
                                read=self.on_status_read)
        p2p = Characteristic(self.p2p_uuid,
                             ["write", "write-without-response"],
                             write=self.on_p2p_write)

        class Service(dbus.service.Object):
            def __init__(self):
                super().__init__(bus, peripheral.path + "/service")

            @dbus.service.method("org.freedesktop.DBus.Properties",
                                 in_signature="s", out_signature="a{sv}")
            def GetAll(self, interface):
                return {"UUID": dbus.String(peripheral.service_uuid),
                        "Primary": dbus.Boolean(True),
                        "Characteristics": dbus.Array(
                            [dbus.ObjectPath(status.path), dbus.ObjectPath(p2p.path)],
                            signature="o")}

        class Application(dbus.service.Object):
            def __init__(self, service):
                super().__init__(bus, peripheral.path)
                self.service = service

            @dbus.service.method("org.freedesktop.DBus.ObjectManager",
                                 in_signature="", out_signature="a{oa{sa{sv}}}")
            def GetManagedObjects(self):
                objects = {dbus.ObjectPath(self.service.path): {
                    "org.bluez.GattService1": {
                        "UUID": dbus.String(peripheral.service_uuid),
                        "Primary": dbus.Boolean(True),
                        "Characteristics": dbus.Array(
                            [dbus.ObjectPath(status.path), dbus.ObjectPath(p2p.path)],
                            signature="o")}}}
                for characteristic in (status, p2p):
                    objects[dbus.ObjectPath(characteristic.path)] = {
                        "org.bluez.GattCharacteristic1": {
                            "UUID": dbus.String(characteristic.uuid),
                            "Service": dbus.ObjectPath(self.service.path),
                            "Flags": dbus.Array(characteristic.flags, signature="s"),
                            "Value": dbus.Array([], signature="y")}}
                return objects

        service = Service()
        application = Application(service)
        gatt = dbus.Interface(bus.get_object(BLUEZ, adapter), GATT_MANAGER)
        try:
            gatt.RegisterApplication(dbus.ObjectPath(self.path), {},
                                     reply_handler=lambda: None,
                                     error_handler=lambda error: None)
        except Exception as error:  # noqa: BLE001
            raise RuntimeError(f"GattManager1 refused the application: {error}") from None
        self._app = application

        class Advertisement(dbus.service.Object):
            def __init__(self):
                super().__init__(bus, peripheral.path + "/advertisement0")

            @dbus.service.method("org.freedesktop.DBus.Properties",
                                 in_signature="s", out_signature="a{sv}")
            def GetAll(self, interface):
                return {"Type": dbus.String("peripheral"),
                        "ServiceUUIDs": dbus.Array([peripheral.service_uuid],
                                                   signature="s"),
                        "LocalName": dbus.String(peripheral.device_name),
                        "Discoverable": dbus.Boolean(True),
                        "Includes": dbus.Array(["tx-power"], signature="s")}

        advertisement = Advertisement()
        manager = dbus.Interface(bus.get_object(BLUEZ, adapter), ADV_MANAGER)
        try:
            manager.RegisterAdvertisement(
                dbus.ObjectPath(peripheral.path + "/advertisement0"), {},
                reply_handler=lambda: None,
                error_handler=lambda error: None)
        except Exception as error:  # noqa: BLE001
            raise RuntimeError(f"LEAdvertisingManager1 refused: {error}") from None
        self._advertisement = advertisement
        logging.info("advertising %s as %s", self.service_uuid, self.device_name)

    def stop(self) -> None:
        """Unregister the advertisement first, then the GATT application.

        Order matters: an advertisement that outlives its GATT application
        leaves BlueZ's instance counter incremented, and enough of those make
        the adapter refuse to advertise at all until bluetoothd restarts.
        """
        dbus = _dbus()
        bus = dbus.SystemBus()
        try:
            adapter = adapter_path()
        except RuntimeError:
            return
        for manager_name, target in (
                (ADV_MANAGER, self.path + "/advertisement0"),
                (GATT_MANAGER, self.path)):
            try:
                manager = dbus.Interface(bus.get_object(BLUEZ, adapter), manager_name)
                if manager_name == ADV_MANAGER:
                    manager.UnregisterAdvertisement(dbus.ObjectPath(target))
                else:
                    manager.UnregisterApplication(dbus.ObjectPath(target))
            except Exception:  # noqa: BLE001 - already gone is fine
                pass
        self._advertisement = None
        self._app = None


# --------------------------------------------------------------------------
# Central side (the sender)
# --------------------------------------------------------------------------

def write_characteristic(address: str, service_uuid: str, characteristic_uuid: str,
                         value: bytes) -> None:
    """Write to a characteristic on a peer, via BlueZ.

    BlueZ's client API is GATT-profile based: the interface has to be
    registered before a `GattService1`/`GattCharacteristic1` tree exists to
    call `WriteValue` on. That is a lot of D-Bus objects for one write, so this
    uses the same approach as the peripheral above — export a tiny application,
    let BlueZ resolve the remote service, then write once.
    """
    dbus = _dbus()
    bus = dbus.SystemBus()
    device_path = _find_device(address)
    if device_path is None:
        raise RuntimeError(f"device {address} is not known to BlueZ (scan first)")

    services = dbus.Interface(bus.get_object(BLUEZ, device_path),
                              "org.freedesktop.DBus.Properties")
    try:
        # BlueZ only builds the object tree for a device once something asks for
        # it, and the call is asynchronous, so wait briefly for the service.
        objects = dbus.Interface(bus.get_object(BLUEZ, "/"),
                                 "org.freedesktop.DBus.ObjectManager").GetManagedObjects()
    except Exception as error:  # noqa: BLE001
        raise RuntimeError(f"could not enumerate BlueZ objects: {error}") from None

    characteristic_path = None
    for path, interfaces in objects.items():
        props = interfaces.get("org.bluez.GattCharacteristic1")
        if props and str(props.get("UUID", "")).lower() == characteristic_uuid.lower():
            parent = str(path).rsplit("/", 1)[0]
            service = objects.get(dbus.ObjectPath(parent), {}).get("org.bluez.GattService1")
            if service and str(service.get("UUID", "")).lower() == service_uuid.lower():
                characteristic_path = path
                break
    if characteristic_path is None:
        raise RuntimeError(
            f"{address} does not expose {characteristic_uuid} under {service_uuid} "
            "(connect once so BlueZ resolves its services)")
    characteristic = dbus.Interface(bus.get_object(BLUEZ, characteristic_path),
                                    "org.bluez.GattCharacteristic1")
    characteristic.WriteValue(dbus.Array(value, signature="y"), {})


def read_characteristic(address: str, characteristic_uuid: str) -> bytes:
    """Read a characteristic from a peer, via BlueZ."""
    dbus = _dbus()
    bus = dbus.SystemBus()
    objects = dbus.Interface(bus.get_object(BLUEZ, "/"),
                             "org.freedesktop.DBus.ObjectManager").GetManagedObjects()
    for path, interfaces in objects.items():
        props = interfaces.get("org.bluez.GattCharacteristic1")
        if props and str(props.get("UUID", "")).lower() == characteristic_uuid.lower():
            characteristic = dbus.Interface(bus.get_object(BLUEZ, path),
                                            "org.bluez.GattCharacteristic1")
            return bytes(bytearray(characteristic.ReadValue({})))
    raise RuntimeError(f"{address} does not expose {characteristic_uuid}")


def _find_device(address: str) -> str | None:
    dbus = _dbus()
    bus = dbus.SystemBus()
    manager = dbus.Interface(bus.get_object(BLUEZ, "/"),
                             "org.freedesktop.DBus.ObjectManager")
    for path, interfaces in manager.GetManagedObjects().items():
        device = interfaces.get("org.bluez.Device1")
        if device and str(device.get("Address", "")).lower() == address.lower():
            return str(path)
    return None
