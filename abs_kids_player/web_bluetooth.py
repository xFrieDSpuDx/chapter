"""Share Bluetooth commands and the latest appliance state with the admin page."""

import json
import re
from time import time

from .player_control import load_web_player_status, status_path
from .storage import write_json_atomically


SPEAKER_ACTIONS = frozenset(
    {"speaker_scan", "speaker_cancel", "speaker_connect", "speaker_disconnect"}
)
RECEIVER_ACTIONS = frozenset({"receiver_start", "receiver_stop", "receiver_confirm"})
BLUETOOTH_ACTIONS = SPEAKER_ACTIONS | RECEIVER_ACTIONS


def valid_target(action: str, address: str, session: str) -> bool:
    if action in ("speaker_connect", "speaker_disconnect"):
        return bool(re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", address))
    if action == "receiver_stop":
        return bool(re.fullmatch(r"[0-9a-f]{32}", session))
    if action == "receiver_confirm":
        return bool(re.fullmatch(r"[0-9a-f]{32}:[1-9][0-9]{0,2}", session))
    return action in BLUETOOTH_ACTIONS


def bluetooth_status_path():
    return status_path().with_name("web-bluetooth-status.json")


def load_bluetooth_status() -> dict:
    # The player status heartbeat already does the periodic write.
    if time() - load_web_player_status().updated_at > 15:
        return {}
    try:
        data = json.loads(bluetooth_status_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class BluetoothStatusPublisher:
    def __init__(self):
        self.previous = None
        self.retry_after = 0.0

    def publish(self, state: dict, now: float) -> None:
        if state == self.previous or now < self.retry_after:
            return
        try:
            write_json_atomically(bluetooth_status_path(), state)
        except OSError as error:
            print(f"Could not publish Bluetooth status: {type(error).__name__}")
            self.retry_after = now + 5
            return
        self.previous = state
