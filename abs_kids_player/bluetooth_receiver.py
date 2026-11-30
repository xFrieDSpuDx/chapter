"""Run an opt-in phone audio session with an on-device pairing confirmation."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass

from .bluetooth_audio import set_bluetooth_power
from .bluetooth_receiver_bluez import BluezReceiver, PairingPrompt, Phone, ReceiverError
from .display_frames import TwoLineFrame


PAIRING_SECONDS = 90
DEVICE_POLL_SECONDS = 0.5
BOOT_RESTORE_ATTEMPTS = 15


def receiver_gain(percent: int, muted: bool, limit: int) -> float:
    return 0.0 if muted else max(0, min(percent, limit, 100)) / 100


class ReceiverAudio:
    def __init__(self, gst, phone: Phone, open_capture, gain: float) -> None:
        if not phone.sample_format or phone.rate <= 0 or not 1 <= phone.channels <= 2:
            raise ReceiverError("Unsupported phone audio")
        self.gst = gst
        with ExitStack() as cleanup:
            fd = cleanup.enter_context(open_capture(phone.pcm_path))
            # fdsrc can stop waiting for data when the phone suspends its media stream.
            self.pipeline = gst.parse_launch(
                f"fdsrc fd={fd} ! rawaudioparse pcm-format={phone.sample_format} "
                f"sample-rate={phone.rate} num-channels={phone.channels} "
                "! audioconvert ! audioresample ! volume name=chapter_gain "
                "! alsasink device=default sync=false"
            )
            cleanup.callback(self.pipeline.set_state, gst.State.NULL)
            self.gain_element = self.pipeline.get_by_name("chapter_gain")
            self.set_gain(gain)
            if self.pipeline.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
                self.poll()
                raise ReceiverError("Could not open phone audio")
            self.cleanup = cleanup.pop_all()

    def set_gain(self, gain: float) -> None:
        self.gain_element.set_property("volume", gain)

    def poll(self) -> bool:
        message = self.pipeline.get_bus().pop_filtered(
            self.gst.MessageType.ERROR | self.gst.MessageType.EOS
        )
        if message is None:
            return True
        if message.type == self.gst.MessageType.ERROR:
            error, debug = message.parse_error()
            print(f"Bluetooth receiver audio failed: {error} ({debug})")
            raise ReceiverError("Phone audio stopped")
        return False

    def close(self) -> None:
        self.cleanup.close()


@dataclass(frozen=True)
class ReceiverNotice:
    frame: TwoLineFrame
    finished: bool = False
    pairing_request: int | None = None
    phone_address: str = ""


class ReceiverSession:
    def __init__(self, load_gstreamer: Callable, gain: float, *, saved_phone: str = "") -> None:
        self.load_gstreamer = load_gstreamer
        self.gain = gain
        self.saved_phone = saved_phone
        self.notices: queue.SimpleQueue[ReceiverNotice] = queue.SimpleQueue()
        self.cancel = threading.Event()
        self.approvals: queue.SimpleQueue[int] = queue.SimpleQueue()
        self.thread = threading.Thread(
            target=self.run, name="chapter-bluetooth-receiver", daemon=True
        )

    def run(self) -> None:
        try:
            outcome = self.listen()
        except Exception as error:
            print(f"Bluetooth receiver failed: {error}")
            outcome = TwoLineFrame(
                "Receiver unavailable",
                str(error) if isinstance(error, ReceiverError) else "See OLED log",
            )
        self.notices.put(ReceiverNotice(outcome, finished=True))

    def listen(
        self,
        *,
        backend=BluezReceiver,
        audio_factory=ReceiverAudio,
        power=set_bluetooth_power,
        clock=time.monotonic,
    ) -> TwoLineFrame:
        with ExitStack() as cleanup:
            bluetooth = self.open_backend(cleanup, backend, power)
            if bluetooth is None:
                return TwoLineFrame("Bluetooth audio", "Stopped")
            return self.listen_to_phone(bluetooth, audio_factory, clock)

    def open_backend(self, cleanup, backend, power):
        # The OLED service can start before Bluetooth and BlueALSA on a cold boot.
        attempts = BOOT_RESTORE_ATTEMPTS if self.saved_phone else 1
        for attempt in range(attempts):
            if self.cancel.is_set():
                return None
            try:
                if not power(True).success:
                    raise ReceiverError("Bluetooth could not start")
                return cleanup.enter_context(backend(PAIRING_SECONDS, self.saved_phone))
            except ReceiverError:
                if attempt == attempts - 1:
                    raise
                if self.cancel.wait(1):
                    return None

    def listen_to_phone(self, bluetooth, audio_factory, clock) -> TwoLineFrame:
        audio = None
        phone = None
        open_stream = None
        remembered_phone = self.saved_phone
        pairing_deadline = clock() + PAIRING_SECONDS
        next_devices_at = 0.0
        previous_notice = connection_notice(None, False, remembered_phone)
        phone_linked = False
        title, artist = "", ""
        shown_gain = self.gain
        self.notices.put(previous_notice)
        try:
            while not self.cancel.is_set():
                bluetooth.pump()
                while not self.approvals.empty():
                    bluetooth.approve(self.approvals.get_nowait())
                now = clock()
                if now >= next_devices_at:
                    next_devices_at = now + DEVICE_POLL_SECONDS
                    phone = bluetooth.connected_phone()
                    phone_linked = phone is not None or bluetooth.phone_linked()
                    title, artist = bluetooth.track(phone.path) if phone is not None else ("", "")
                    if not remembered_phone and phone is not None:
                        remembered_phone = phone.address
                        bluetooth.close_pairing()
                    if self.cancel.is_set():
                        break
                    stream = phone if phone is not None and phone.running else None
                    if audio is not None and stream != open_stream:
                        audio.close()
                        audio = open_stream = None
                    if audio is None and stream is not None:
                        shown_gain = self.gain
                        audio = audio_factory(
                            self.load_gstreamer(), stream, bluetooth.open_capture, shown_gain
                        )
                        open_stream = stream
                if not remembered_phone and now >= pairing_deadline:
                    if phone_linked:
                        return TwoLineFrame("Phone linked", "Media audio unavailable")
                    return TwoLineFrame("Bluetooth audio", "Pairing timed out")
                if audio is not None:
                    if shown_gain != self.gain:
                        shown_gain = self.gain
                        audio.set_gain(shown_gain)
                    if not audio.poll():
                        audio.close()
                        audio = open_stream = None
                if phone is None:
                    notice = connection_notice(
                        bluetooth.pairing_prompt, phone_linked, remembered_phone
                    )
                elif audio is None:
                    notice = ReceiverNotice(
                        TwoLineFrame(phone.name, "Play audio on phone"), phone_address=phone.address
                    )
                else:
                    frame = (
                        TwoLineFrame(title, artist or phone.name)
                        if title
                        else TwoLineFrame("Bluetooth audio", phone.name)
                    )
                    notice = ReceiverNotice(frame, phone_address=phone.address)
                if notice != previous_notice:
                    self.notices.put(notice)
                    previous_notice = notice
                self.cancel.wait(0.05)
        finally:
            if audio is not None:
                audio.close()
        return TwoLineFrame("Bluetooth audio", "Stopped")


def connection_notice(
    prompt: PairingPrompt | None,
    phone_linked: bool,
    remembered_phone: str,
) -> ReceiverNotice:
    if prompt is None:
        message = "Connect saved phone" if remembered_phone else "Pair on your phone"
        if phone_linked:
            message = "Connecting media audio…"
        return ReceiverNotice(
            TwoLineFrame("Bluetooth audio", message), phone_address=remembered_phone
        )
    if prompt.media:
        instruction = "Allow phone audio"
    elif prompt.passkey is None:
        instruction = "Select to pair"
    else:
        instruction = f"Confirm {prompt.passkey:06d}"
    return ReceiverNotice(TwoLineFrame(prompt.name, instruction), pairing_request=prompt.number)
