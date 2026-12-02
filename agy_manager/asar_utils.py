"""Pure-Python Electron ASAR package.json version parser and localization marker scanner."""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path
from typing import Optional

from .paths import is_reparse_point

MAX_HEADER_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_BYTES = 1024 * 1024

LOCALIZATION_MARKERS = (
    b"// Antigravity 2.0 Chinese Localization Engine",
    b"menuTranslationMap",
    b"DOM_TRANSLATOR_INJECTION",
)


def _extract_pkg_version(raw: bytes) -> Optional[str]:
    try:
        meta = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    ver = meta.get("version")
    if not isinstance(ver, str) or not ver.strip() or len(ver) > 128:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ver):
        return None
    return ver.strip()


def read_asar_package_version(asar_path: Path) -> Optional[str]:
    """Read package.json version from an Electron ASAR archive without extracting it."""
    try:
        if not asar_path.is_file() or is_reparse_point(asar_path) or asar_path.is_symlink():
            return None
        archive_size = asar_path.stat().st_size
        if archive_size < 16:
            return None
        with asar_path.open("rb") as f:
            prefix = f.read(8)
            if len(prefix) != 8:
                return None
            first_u32, header_size = struct.unpack("<II", prefix)
            if first_u32 != 4:
                return None
            if (
                header_size < 8
                or header_size > MAX_HEADER_BYTES
                or header_size % 4 != 0
                or header_size > archive_size - 8
            ):
                return None
            header = f.read(header_size)
            if len(header) != header_size:
                return None
            payload_size, json_size = struct.unpack("<Ii", header[:8])
            aligned = 8 + math.ceil(json_size / 4) * 4 if json_size > 0 else -1
            if payload_size != header_size - 4 or json_size <= 0 or json_size > header_size - 8 or aligned != header_size:
                return None
            tree = json.loads(header[8 : 8 + json_size].decode("utf-8"))
            if not isinstance(tree, dict):
                return None
            files = tree.get("files")
            if not isinstance(files, dict) or "package.json" not in files:
                return None
            entry = files["package.json"]
            if not isinstance(entry, dict) or "link" in entry or "files" in entry:
                return None
            size = entry.get("size")
            if not isinstance(size, int) or size < 1 or size > MAX_PACKAGE_BYTES:
                return None
            unpacked = entry.get("unpacked")
            if unpacked is True:
                unpacked_dir = Path(f"{asar_path}.unpacked")
                if not unpacked_dir.is_dir() or is_reparse_point(unpacked_dir):
                    return None
                pkg_file = unpacked_dir / "package.json"
                if not pkg_file.is_file() or is_reparse_point(pkg_file) or pkg_file.stat().st_size != size:
                    return None
                return _extract_pkg_version(pkg_file.read_bytes())
            offset_str = entry.get("offset")
            if not isinstance(offset_str, str) or not offset_str.isdigit():
                return None
            offset = int(offset_str)
            pos = 8 + header_size + offset
            if offset < 0 or pos < 8 + header_size or size > archive_size - pos:
                return None
            f.seek(pos)
            data = f.read(size)
            if len(data) != size:
                return None
            return _extract_pkg_version(data)
    except Exception:
        return None


def is_localized_asar(asar_path: Path) -> bool:
    """Return True if the ASAR contains any known Antigravity Chinese Localization markers."""
    try:
        if not asar_path.is_file() or is_reparse_point(asar_path):
            return False
        chunk_size = 4 * 1024 * 1024
        overlap = 256
        tail = b""
        with asar_path.open("rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                buf = tail + chunk
                for marker in LOCALIZATION_MARKERS:
                    if marker in buf:
                        return True
                tail = buf[-overlap:]
        return False
    except Exception:
        return False


def normalize_version(version: Optional[str]) -> str:
    if not version:
        return ""
    s = version.strip().lstrip("vV")
    parts = s.split(".")
    # Trim trailing .0 from 4-part PE versions (e.g. 2.37.0.0 -> 2.37.0)
    if len(parts) == 4 and parts[3] == "0":
        parts = parts[:3]
    return ".".join(parts)
