"""Render the owner-facing Bluetooth page."""

from .admin_layout import ASSET_DIR, TEMPLATE_DIR, render_admin_page


PAGE = (TEMPLATE_DIR / "bluetooth.html").read_text(encoding="utf-8")
STYLES = (ASSET_DIR / "bluetooth.css").read_text(encoding="utf-8")
SCRIPT = (ASSET_DIR / "bluetooth.js").read_text(encoding="utf-8")


def render_bluetooth(csrf_token: str) -> str:
    return render_admin_page(
        "Bluetooth · Chapter",
        "connections",
        PAGE,
        styles=STYLES,
        scripts=f"<script>{SCRIPT}</script>",
        csrf_token=csrf_token,
        parent=("Connections", "/?tab=connections"),
    )
