"""BlueZ pairing and BlueALSA capture discovery for a single phone session."""

import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from .bluetooth_audio import is_mac_address


BLUEZ = "org.bluez"
BLUEALSA = "org.bluealsa"
PCM = "org.bluealsa.PCM1"
ADAPTER = "org.bluez.Adapter1"
AGENT = "org.bluez.Agent1"
AGENT_MANAGER = "org.bluez.AgentManager1"
DEVICE = "org.bluez.Device1"
MEDIA_CONTROL = "org.bluez.MediaControl1"
MEDIA_PLAYER = "org.bluez.MediaPlayer1"
PROPERTIES = "org.freedesktop.DBus.Properties"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"
AGENT_PATH = "/org/chapter/ReceiverAgent"
AUDIO_SOURCE = "0000110a-0000-1000-8000-00805f9b34fb"
AUDIO_SINK = "0000110b-0000-1000-8000-00805f9b34fb"
ADVANCED_AUDIO = "0000110d-0000-1000-8000-00805f9b34fb"
MEDIA_REMOTE_CONTROL = "0000110e-0000-1000-8000-00805f9b34fb"
# BlueZ asks to authorize AVDTP and AVCTP with their protocol-level service UUIDs.
MEDIA_SERVICES = frozenset({AUDIO_SOURCE, AUDIO_SINK, ADVANCED_AUDIO, MEDIA_REMOTE_CONTROL})
PCM_FORMATS = {
    0x0108: "u8",
    0x8210: "s16le",
    0x8318: "s24le",
    0x8418: "s24-32le",
    0x8420: "s32le",
}
AGENT_XML = """
<node><interface name="org.bluez.Agent1">
  <method name="Release"/>
  <method name="Cancel"/>
  <method name="RequestAuthorization"><arg type="o" direction="in"/></method>
  <method name="RequestConfirmation"><arg type="o" direction="in"/><arg type="u" direction="in"/></method>
  <method name="AuthorizeService"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
</interface></node>
"""


class ReceiverError(RuntimeError):
    """A receiver failure that can be described on the OLED."""


@dataclass(frozen=True)
class Phone:
    path: str
    address: str
    name: str
    pcm_path: str
    running: bool
    rate: int
    channels: int
    sample_format: str


def bonded(device: dict) -> bool:
    return bool(device.get("Paired") or device.get("Bonded"))


def track_for_phone(devices: dict, phone_path: str) -> tuple[str, str]:
    control = devices.get(phone_path, {}).get(MEDIA_CONTROL, {})
    addressed = control.get("Player", "")
    players = {
        path: interfaces[MEDIA_PLAYER]
        for path, interfaces in devices.items()
        if path.startswith(phone_path + "/") and MEDIA_PLAYER in interfaces
    }
    if addressed.startswith(phone_path + "/"):
        player = players.get(addressed, {})
    else:
        player = next((value for value in players.values() if value.get("Status") == "playing"), {})
    track = player.get("Track", {})
    return track_text(track.get("Title")), track_text(track.get("Artist"))


def track_text(value: object) -> str:
    return " ".join(value.split())[:250] if isinstance(value, str) else ""


def capture_phone(pcms: dict, devices: dict, adapter: str, selected: str = "") -> Phone | None:
    for pcm_path, interfaces in pcms.items():
        pcm = interfaces.get(PCM, {})
        path = pcm.get("Device", "")
        if (
            pcm.get("Transport") != "A2DP-sink"
            or pcm.get("Mode") != "source"
            or not path.startswith(adapter + "/")
            or (selected and path != selected)
        ):
            continue
        device = devices.get(path, {}).get(DEVICE, {})
        address = device.get("Address", "")
        if (
            (selected == path or bonded(device))
            and device.get("Connected")
            and is_mac_address(address)
        ):
            return Phone(
                path,
                address,
                device.get("Alias") or address,
                pcm_path,
                pcm.get("Running", True),
                pcm.get("Rate", pcm.get("Sampling", 0)),
                pcm.get("Channels", 0),
                PCM_FORMATS.get(pcm.get("Format"), ""),
            )
    return None


@dataclass(frozen=True)
class PairingPrompt:
    number: int
    name: str
    passkey: int | None
    media: bool = False


class BluezReceiver:
    def __init__(self, pairing_seconds: int, saved_phone: str = "") -> None:
        from gi.repository import Gio, GLib

        self.gio, self.glib = Gio, GLib
        self.context = GLib.MainContext.new()
        self.bus = None
        self.adapter = ""
        self.adapter_before = {}
        self.registration = 0
        self.agent_registered = False
        self.agent_sender = ""
        self.pairing_seconds = pairing_seconds
        self.saved_phone = saved_phone
        self.reconnect_cancel = None
        self.pairing_open = False
        self.selected = ""
        self.connected_path = ""
        self.devices = {}
        self.pending = None
        self.pairing_prompt = None
        self.request_number = 0

    def __enter__(self):
        gio = self.gio
        self.context.push_thread_default()
        try:
            address = gio.dbus_address_get_for_bus_sync(gio.BusType.SYSTEM, None)
            self.bus = gio.DBusConnection.new_for_address_sync(
                address,
                gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None,
                None,
            )
            self.devices = self.objects(BLUEZ, "/")
            self.adapter = next(
                (
                    path
                    for path, interfaces in sorted(self.devices.items())
                    if interfaces.get(ADAPTER, {}).get("Powered")
                ),
                "",
            )
            if not self.adapter:
                raise ReceiverError("No Bluetooth adapter")
            profiles = self.call(
                BLUEALSA,
                "/org/bluealsa",
                PROPERTIES,
                "Get",
                "(ss)",
                ("org.bluealsa.Manager1", "Profiles"),
            ).unpack()[0]
            if "A2DP-sink" not in profiles:
                raise ReceiverError("Receiver setup needed")
            if self.saved_phone:
                self.select_saved_phone()
            self.register_agent()
            if self.saved_phone:
                self.reconnect_saved_phone()
            else:
                self.open_pairing(self.devices[self.adapter][ADAPTER])
            return self
        except self.glib.Error as error:
            self.__exit__(None, None, None)
            raise ReceiverError("Bluetooth could not start") from error
        except Exception:
            self.__exit__(None, None, None)
            raise

    def call(self, service, path, interface, method, signature=None, values=()):
        arguments = self.glib.Variant(signature, values) if signature else None
        return self.bus.call_sync(
            service,
            path,
            interface,
            method,
            arguments,
            None,
            self.gio.DBusCallFlags.NONE,
            1500,
            None,
        )

    def objects(self, service, path):
        return self.call(service, path, OBJECT_MANAGER, "GetManagedObjects").unpack()[0]

    def select_saved_phone(self):
        path = self.adapter + "/dev_" + self.saved_phone.replace(":", "_")
        device = self.devices.get(path, {}).get(DEVICE, {})
        if not bonded(device):
            raise ReceiverError("Saved phone is no longer paired")
        self.selected = path

    def reconnect_saved_phone(self):
        # AuthorizeService may arrive before this call returns. Keep pumping D-Bus.
        self.reconnect_cancel = self.gio.Cancellable.new()
        self.bus.call(
            BLUEZ,
            self.selected,
            DEVICE,
            "ConnectProfile",
            self.glib.Variant("(s)", (AUDIO_SOURCE,)),
            None,
            self.gio.DBusCallFlags.NONE,
            8000,
            self.reconnect_cancel,
            self.finish_reconnect,
        )

    def finish_reconnect(self, connection, result, _user_data=None):
        try:
            connection.call_finish(result)
        except self.glib.Error:
            # The listener can still connect from the phone if it is out of range.
            pass
        else:
            self.connected_path = self.selected
        finally:
            self.reconnect_cancel = None

    def register_agent(self):
        self.agent_sender = self.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetNameOwner",
            "(s)",
            (BLUEZ,),
        ).unpack()[0]
        interface = self.gio.DBusNodeInfo.new_for_xml(AGENT_XML).interfaces[0]
        self.registration = self.bus.register_object(
            AGENT_PATH, interface, self.handle_agent, None, None
        )
        self.call(
            BLUEZ,
            "/org/bluez",
            AGENT_MANAGER,
            "RegisterAgent",
            "(os)",
            (AGENT_PATH, "DisplayYesNo"),
        )
        self.agent_registered = True
        self.call(BLUEZ, "/org/bluez", AGENT_MANAGER, "RequestDefaultAgent", "(o)", (AGENT_PATH,))

    def set_adapter(self, key, signature, value):
        variant = self.glib.Variant(signature, value)
        self.call(BLUEZ, self.adapter, PROPERTIES, "Set", "(ssv)", (ADAPTER, key, variant))

    def open_pairing(self, properties):
        self.adapter_before = {
            "Discoverable": ("b", properties["Discoverable"]),
            "Pairable": ("b", properties["Pairable"]),
            "DiscoverableTimeout": ("u", properties["DiscoverableTimeout"]),
            "PairableTimeout": ("u", properties["PairableTimeout"]),
        }
        for key in ("Discoverable", "Pairable"):
            self.set_adapter(key, "b", False)
            self.set_adapter(key + "Timeout", "u", self.pairing_seconds)
        self.pairing_open = True
        self.set_adapter("Pairable", "b", True)
        self.set_adapter("Discoverable", "b", True)

    def close_pairing(self):
        if self.pairing_open:
            self.pairing_open = False
            self.drop_prompt()
            self.set_adapter("Discoverable", "b", False)
            self.set_adapter("Pairable", "b", False)

    def handle_agent(self, _bus, sender, _path, _interface, method, arguments, invocation):
        if sender != self.agent_sender:
            self.reject(invocation)
            return
        if method in ("Release", "Cancel"):
            self.drop_prompt()
            if method == "Release":
                self.agent_registered = False
            invocation.return_value(None)
            return
        path, *values = arguments.unpack()
        if not path.startswith(self.adapter + "/") or (self.selected and self.selected != path):
            self.reject(invocation)
        elif method == "AuthorizeService":
            self.authorize_audio(path, values[0], invocation)
        elif self.pairing_open and method in ("RequestAuthorization", "RequestConfirmation"):
            self.request_approval(path, invocation, passkey=values[0] if values else None)
        else:
            self.reject(invocation)

    def request_approval(self, path, invocation, *, passkey=None, media=False):
        if self.pending is not None:
            pending_path, requests = self.pending
            if pending_path != path:
                self.reject(invocation)
                return
            if media:
                requests.append(invocation)
                return
            # If a pairing challenge arrives while media is waiting, require the
            # new pairing confirmation. An earlier media click cannot accept it.
            if not self.pairing_prompt.media:
                self.reject(invocation)
                return
        else:
            requests = []
        requests.append(invocation)
        self.pending = path, requests
        device = self.devices.get(path, {}).get(DEVICE, {})
        name = device.get("Alias") or path.rsplit("/dev_", 1)[-1].replace("_", ":")
        self.request_number += 1
        self.pairing_prompt = PairingPrompt(self.request_number, name, passkey, media=media)

    def authorize_audio(self, path, uuid, invocation):
        uuid = uuid.lower()
        if uuid not in MEDIA_SERVICES:
            self.reject(invocation)
            return
        if self.pending is None and (
            self.selected == path or bonded(self.devices.get(path, {}).get(DEVICE, {}))
        ):
            if uuid != MEDIA_REMOTE_CONTROL:
                self.selected = path
            invocation.return_value(None)
            return
        if not self.pairing_open:
            self.reject(invocation)
            return
        # Device1 may not have been published when BlueZ asks for media access.
        # Wait for the service poll to verify the bond, or ask the listener.
        self.request_approval(path, invocation, media=True)

    @staticmethod
    def reject(invocation):
        invocation.return_dbus_error(
            "org.bluez.Error.Rejected", "Pair from Chapter's receiver screen"
        )

    def drop_prompt(self):
        if self.pending is not None:
            for invocation in self.pending[1]:
                self.reject(invocation)
        self.pending = self.pairing_prompt = None

    def approve(self, number: int):
        if (
            self.pairing_prompt is None
            or self.pairing_prompt.number != number
            or not self.pairing_open
        ):
            return
        self.selected, requests = self.pending
        self.pending = self.pairing_prompt = None
        for invocation in requests:
            invocation.return_value(None)

    def pump(self):
        while self.context.pending():
            self.context.iteration(False)

    def connected_phone(self) -> Phone | None:
        self.devices = self.objects(BLUEZ, "/")
        if self.pairing_prompt is not None and self.pairing_prompt.media:
            path = self.pending[0]
            if bonded(self.devices.get(path, {}).get(DEVICE, {})):
                self.approve(self.pairing_prompt.number)
        phone = capture_phone(
            self.objects(BLUEALSA, "/org/bluealsa"), self.devices, self.adapter, self.selected
        )
        if phone is not None:
            self.selected = self.connected_path = phone.path
        return phone

    def phone_linked(self) -> bool:
        for path, interfaces in self.devices.items():
            if not path.startswith(self.adapter + "/"):
                continue
            device = interfaces.get(DEVICE, {})
            if not device.get("Connected"):
                continue
            if self.selected:
                if path == self.selected:
                    return True
            elif bonded(device) and AUDIO_SOURCE in {
                uuid.lower() for uuid in device.get("UUIDs", ())
            }:
                return True
        return False

    def track(self, phone_path: str) -> tuple[str, str]:
        return track_for_phone(self.devices, phone_path)

    @contextmanager
    def open_capture(self, pcm_path: str):
        reply, descriptors = self.bus.call_with_unix_fd_list_sync(
            BLUEALSA,
            pcm_path,
            PCM,
            "Open",
            None,
            None,
            self.gio.DBusCallFlags.NONE,
            1500,
            None,
            None,
        )
        data_handle, control_handle = reply.unpack()
        with ExitStack() as cleanup:
            data_fd = descriptors.get(data_handle)
            cleanup.callback(os.close, data_fd)
            control_fd = descriptors.get(control_handle)
            cleanup.callback(os.close, control_fd)
            del descriptors
            yield data_fd

    def __exit__(self, *_error):
        try:
            disconnect_path = self.connected_path
            if self.reconnect_cancel is not None:
                self.reconnect_cancel.cancel()
                disconnect_path = disconnect_path or self.selected
            self.cleanup(self.close_pairing)
            if disconnect_path:
                self.cleanup(self.call, BLUEZ, disconnect_path, DEVICE, "Disconnect")
            if self.agent_registered:
                self.cleanup(
                    self.call,
                    BLUEZ,
                    "/org/bluez",
                    AGENT_MANAGER,
                    "UnregisterAgent",
                    "(o)",
                    (AGENT_PATH,),
                )
            for key in ("DiscoverableTimeout", "PairableTimeout", "Discoverable", "Pairable"):
                if key in self.adapter_before:
                    self.cleanup(self.set_adapter, key, *self.adapter_before[key])
            if self.bus is not None:
                if self.registration:
                    self.bus.unregister_object(self.registration)
                self.bus.close_sync(None)
        finally:
            self.context.pop_thread_default()

    @staticmethod
    def cleanup(action, *args):
        try:
            action(*args)
        except Exception as error:
            print(f"Bluetooth receiver cleanup failed: {error}")
