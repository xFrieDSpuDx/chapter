"""Remember which phone was listening when Chapter shuts down."""

import json

from .bluetooth_audio import is_mac_address
from .player_state import state_path
from .storage import write_json_atomically


def load_receiver_phone() -> str:
    path = state_path().with_name("bluetooth-receiver.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    phone = data.get("phone") if isinstance(data, dict) else None
    return phone.strip().upper() if isinstance(phone, str) and is_mac_address(phone) else ""


def save_receiver_phone(address: str) -> None:
    path = state_path().with_name("bluetooth-receiver.json")
    write_json_atomically(path, {"phone": address}, durable=True)
