"""Desktop entry point for Antigravity Plugin Manager."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from agy_manager.bridge import ManagerApi
from agy_manager.version import APP_TITLE, APP_VERSION


def resolve_ui_index() -> Path:
    """Resolve ui/index.html both in source mode and inside a PyInstaller frozen bundle."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        base = Path(__file__).resolve().parent
    index = base / "ui" / "index.html"
    if not index.is_file():
        raise FileNotFoundError(f"Missing UI asset: {index}")
    return index


def main() -> int:
    parser = argparse.ArgumentParser(description=f"{APP_TITLE} v{APP_VERSION}")
    parser.add_argument("--debug", action="store_true", help="Enable WebView DevTools")
    parser.add_argument("--data-dir", default="", help="Override manager data/backups/logs directory (portable mode)")
    parser.add_argument("--smoke-check", action="store_true", help="Verify bundled UI and backend modules, then exit")
    args = parser.parse_args()

    if args.data_dir:
        os.environ["AGY_MANAGER_DATA_DIR"] = str(Path(args.data_dir).resolve())

    index_html = resolve_ui_index()
    api = ManagerApi()

    if args.smoke_check:
        overview = api.get_overview(probe_proxy=False)
        print(f"SMOKE_OK version={overview['app']['version']} ui={index_html} client_installed={overview['client']['installed']} installed_plugins={len(overview['installed_plugins'])}")
        return 0

    import webview

    # Keep Edge WebView2 user data under manager data dir
    base_data = Path(os.environ["AGY_MANAGER_DATA_DIR"]) if os.environ.get("AGY_MANAGER_DATA_DIR") else (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AntigravityPluginManager"
    )
    storage_dir = base_data / "webview2"
    storage_dir.mkdir(parents=True, exist_ok=True)

    window = webview.create_window(
        title=f"{APP_TITLE} v{APP_VERSION}",
        url=index_html.as_uri(),
        js_api=api,
        width=1180,
        height=780,
        min_size=(960, 640),
        background_color="#0f1117",
        text_select=True,
    )
    api.attach_window(window)

    webview.start(
        gui="edgechromium" if os.name == "nt" else None,
        debug=args.debug,
        storage_path=str(storage_dir),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
