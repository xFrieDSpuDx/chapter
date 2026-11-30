"""Hand audio to a phone without waiting on Bluetooth from the OLED loop."""

from concurrent.futures import Future
from uuid import uuid4

from .bluetooth_receiver import ReceiverNotice, ReceiverSession
from .bluetooth_receiver_state import save_receiver_phone
from .display_frames import TwoLineFrame


class OledReceiver:
    def __init__(self, load_gstreamer, session_factory=ReceiverSession, *, saved_phone=""):
        self.load_gstreamer = load_gstreamer
        self.session_factory = session_factory
        self.handoff: Future[float | None] | None = None
        self.session: ReceiverSession | None = None
        self.speakers_released: Future | None = None
        self.session_id = ""
        self.frame = TwoLineFrame("Phone audio is off", "")
        self.stopping = False
        self.pairing_request = None
        self.saved_book = False
        self.saved_phone = saved_phone
        self.session_phone = ""

    @property
    def active(self) -> bool:
        return self.handoff is not None or self.session is not None

    @property
    def pairing(self) -> bool:
        return self.active and not self.session_phone and not self.stopping

    def start(
        self,
        handoff: Future[float | None],
        speakers_released: Future | None = None,
        *,
        restore: bool = False,
    ) -> None:
        self.stopping = self.saved_book = False
        self.session_id = uuid4().hex
        self.session_phone = self.saved_phone if restore else ""
        self.frame = TwoLineFrame("Bluetooth audio", "Starting…")
        self.pairing_request = None
        self.handoff = handoff
        self.speakers_released = speakers_released

    @property
    def approval_token(self) -> str:
        return (
            f"{self.session_id}:{self.pairing_request}"
            if self.pairing_request is not None and not self.stopping
            else ""
        )

    def confirm(self, token: str) -> bool:
        if not token or token != self.approval_token or self.session is None:
            return False
        self.session.approvals.put(self.pairing_request)
        self.pairing_request = None
        return True

    def select(self) -> None:
        if not self.confirm(self.approval_token):
            self.stop()

    def stop(self) -> None:
        self.suspend()
        self.remember_phone("")

    def suspend(self) -> None:
        """Release audio for service shutdown without turning off the receiver preference."""
        self.stopping = True
        if self.active:
            self.frame = TwoLineFrame("Bluetooth audio", "Stopping…")
        if self.session is not None:
            self.session.cancel.set()

    def remember_phone(self, address: str) -> None:
        if address == self.saved_phone:
            return
        try:
            save_receiver_phone(address)
        except OSError as error:
            print(f"Could not save phone audio preference: {error}")
            return
        self.saved_phone = address

    def poll(self, gain: float) -> ReceiverNotice | None:
        if self.handoff is not None:
            if not self.handoff.done() or (
                self.speakers_released is not None and not self.speakers_released.done()
            ):
                return None
            handoff, self.handoff = self.handoff, None
            self.speakers_released = None
            try:
                self.saved_book = handoff.result() is not None
                if self.stopping:
                    return self.record_notice(
                        ReceiverNotice(TwoLineFrame("Bluetooth audio", "Stopped"), finished=True)
                    )
                self.session = self.session_factory(
                    self.load_gstreamer, gain, saved_phone=self.session_phone
                )
                self.session.thread.start()
            except Exception as error:
                self.session = None
                print(f"Bluetooth receiver handoff failed: {error}")
                return self.record_notice(
                    ReceiverNotice(
                        TwoLineFrame("Receiver unavailable", "See OLED log"), finished=True
                    )
                )
        if self.session is None:
            return None
        self.session.gain = gain
        notice = None
        while not self.session.notices.empty():
            notice = self.session.notices.get_nowait()
            if notice.phone_address and not self.stopping:
                self.session_phone = notice.phone_address
                self.remember_phone(self.session_phone)
            if notice.finished:
                self.session = None
                break
        if notice is not None and (notice.finished or not self.stopping):
            return self.record_notice(notice)
        return None

    def record_notice(self, notice: ReceiverNotice) -> ReceiverNotice:
        self.frame = notice.frame
        self.pairing_request = notice.pairing_request
        return notice

    def close(self) -> None:
        self.suspend()
        if self.session is not None:
            self.session.thread.join(timeout=8)
