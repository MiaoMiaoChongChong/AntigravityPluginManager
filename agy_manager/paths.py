"""Path resolution, plain-path safety checks, hashing, atomic writes, and environment discovery."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import stat
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def get_user_profile() -> Path:
    return Path(os.environ.get("USERPROFILE") or str(Path.home())).resolve()


def get_local_appdata() -> Path:
    val = os.environ.get("LOCALAPPDATA")
    if val:
        return Path(val).resolve()
    return (get_user_profile() / "AppData" / "Local").resolve()


def get_appdata() -> Path:
    val = os.environ.get("APPDATA")
    if val:
        return Path(val).resolve()
    return (get_user_profile() / "AppData" / "Roaming").resolve()


@dataclass
class AppPaths:
    profile_root: Path
    local_appdata: Path
    antigravity_dir: Path
    plugins_dir: Path
    skills_dir: Path
    scratch_dir: Path
    proxy_base_dir: Path
    manager_data_dir: Path

    @property
    def antigravity_exe(self) -> Path:
        return self.antigravity_dir / "Antigravity.exe"

    @property
    def app_asar(self) -> Path:
        return self.antigravity_dir / "resources" / "app.asar"

    @property
    def app_asar_bak(self) -> Path:
        return self.antigravity_dir / "resources" / "app.asar.bak"

    @property
    def active_proxy_config(self) -> Path:
        return self.antigravity_dir / "config.json"

    @property
    def global_rule_target(self) -> Path:
        return self.profile_root / ".gemini" / "GEMINI.md"

    @property
    def registry_file(self) -> Path:
        return self.manager_data_dir / "registry.json"

    @property
    def settings_file(self) -> Path:
        return self.manager_data_dir / "settings.json"

    @property
    def backups_dir(self) -> Path:
        return self.manager_data_dir / "backups"

    @property
    def rules_data_dir(self) -> Path:
        return self.manager_data_dir / "rules"

    @property
    def scripts_dir(self) -> Path:
        return self.manager_data_dir / "scripts"

    @property
    def logs_dir(self) -> Path:
        return self.manager_data_dir / "logs"

    def ensure_manager_dirs(self) -> None:
        for d in (
            self.manager_data_dir,
            self.backups_dir,
            self.rules_data_dir,
            self.rules_data_dir / "presets",
            self.rules_data_dir / "state",
            self.rules_data_dir / "backups",
            self.scripts_dir,
            self.logs_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def build_default_paths(
    *,
    profile_root: Optional[Path] = None,
    local_appdata: Optional[Path] = None,
    antigravity_dir: Optional[Path] = None,
    plugins_dir: Optional[Path] = None,
    scratch_dir: Optional[Path] = None,
    manager_data_dir: Optional[Path] = None,
) -> AppPaths:
    prof = (profile_root or get_user_profile()).resolve()
    lapp = (local_appdata or get_local_appdata()).resolve()
    env_data_dir = os.environ.get("AGY_MANAGER_DATA_DIR", "").strip()
    resolved_data_dir = (
        manager_data_dir
        or (Path(env_data_dir) if env_data_dir else (lapp / "AntigravityPluginManager"))
    ).resolve()
    return AppPaths(
        profile_root=prof,
        local_appdata=lapp,
        antigravity_dir=(antigravity_dir or (lapp / "Programs" / "antigravity")).resolve(),
        plugins_dir=(plugins_dir or (prof / ".gemini" / "config" / "plugins")).resolve(),
        skills_dir=(prof / ".gemini" / "config" / "skills").resolve(),
        scratch_dir=(scratch_dir or (prof / ".gemini" / "antigravity" / "scratch")).resolve(),
        proxy_base_dir=(lapp / "antigravity-proxy").resolve(),
        manager_data_dir=resolved_data_dir,
    )


def is_reparse_point(path: Path) -> bool:
    """Return True if path exists and is a Windows reparse point (symlink/junction)."""
    try:
        if os.name == "nt":
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attrs == 0xFFFFFFFF:
                return False
            return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
        return path.is_symlink()
    except OSError:
        return False


def assert_plain_path(path: Path) -> Path:
    """Refuse writing through any symlink or junction along the path chain."""
    resolved = Path(os.path.abspath(str(path)))
    cursor = resolved
    while True:
        if cursor.exists() or cursor.is_symlink():
            if is_reparse_point(cursor) or cursor.is_symlink():
                raise ValueError(f"拒绝通过符号链接或目录联接操作：{cursor}")
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    return resolved


def is_subpath(child: Path, parent: Path) -> bool:
    """Check whether child is strictly inside parent (case-insensitive on Windows)."""
    c = os.path.normcase(os.path.abspath(str(child)))
    p = os.path.normcase(os.path.abspath(str(parent))).rstrip("\\/")
    return c.startswith(p + os.sep)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def sha256_file(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().upper()


def atomic_write_bytes(path: Path, data: Optional[bytes]) -> None:
    """Atomically write bytes to path, or delete path if data is None."""
    target = assert_plain_path(path)
    if data is None:
        if target.is_file():
            target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".agy-mgr-{uuid.uuid4().hex}.tmp"
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    raw = path.read_text(encoding="utf-8-sig")
    return json.loads(raw)


def write_json(path: Path, obj: Any) -> None:
    payload = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload)


def safe_rmtree(path: Path, *, ignore_errors: bool = False) -> None:
    """Remove directory tree safely after verifying it is not a symlink/junction."""
    target = assert_plain_path(path)
    if not target.exists():
        return

    def _on_rm_error(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            if not ignore_errors:
                raise

    shutil.rmtree(target, onerror=_on_rm_error)


def _sync_directory_in_place(
    src_dir: Path,
    dest_dir: Path,
    *,
    preserve_names: tuple[str, ...] = (),
) -> None:
    """Copy all files from src_dir into existing dest_dir and prune obsolete files without breaking locked dirs."""
    preserve_lower = {n.lower() for n in preserve_names}
    src_rel_files: set[str] = set()
    src_rel_dirs: set[str] = set()

    for root, dirs, files in os.walk(src_dir):
        rel_root = Path(root).relative_to(src_dir)
        dest_root = dest_dir / rel_root
        dest_root.mkdir(parents=True, exist_ok=True)
        for d in dirs:
            rel_d = (rel_root / d).as_posix().lower()
            src_rel_dirs.add(rel_d)
        for fname in files:
            rel_f = (rel_root / fname).as_posix().lower()
            src_rel_files.add(rel_f)
            src_file = Path(root) / fname
            dst_file = dest_root / fname
            try:
                if dst_file.exists():
                    os.chmod(dst_file, stat.S_IWRITE)
                shutil.copy2(src_file, dst_file)
            except PermissionError as exc:
                raise PermissionError(
                    f"目标文件正在被其他程序占用，无法覆盖：{dst_file}（请先关闭 Antigravity 或相关插件进程后重试）"
                ) from exc

    # Remove stale files/dirs that no longer exist in src_dir (best-effort on locked dirs)
    for root, dirs, files in os.walk(dest_dir, topdown=False):
        rel_root = Path(root).relative_to(dest_dir)
        top_part = rel_root.parts[0].lower() if rel_root.parts else ""
        if top_part and top_part in preserve_lower:
            continue
        for fname in files:
            if not rel_root.parts and fname.lower() in preserve_lower:
                continue
            rel_f = (rel_root / fname).as_posix().lower()
            if rel_f not in src_rel_files:
                stale_file = Path(root) / fname
                try:
                    os.chmod(stale_file, stat.S_IWRITE)
                    stale_file.unlink()
                except OSError:
                    pass
        for d in dirs:
            if not rel_root.parts and d.lower() in preserve_lower:
                continue
            rel_d = (rel_root / d).as_posix().lower()
            if rel_d not in src_rel_dirs:
                stale_dir = Path(root) / d
                try:
                    stale_dir.rmdir()
                except OSError:
                    pass


def replace_directory_tree(
    src_dir: Path,
    dest_dir: Path,
    *,
    preserve_names: tuple[str, ...] = (),
) -> None:
    """Safely replace dest_dir with src_dir without ever leaving dest_dir half-deleted on file locks."""
    src = Path(src_dir).resolve()
    dest = assert_plain_path(dest_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)

    stage = assert_plain_path(dest.parent / f".{dest.name}.stage-{uuid.uuid4().hex[:8]}")
    backup = assert_plain_path(dest.parent / f".{dest.name}.old-{uuid.uuid4().hex[:8]}")
    try:
        shutil.copytree(src, stage)
        # Preserve requested local runtime entries (e.g. .pet_root, .venv) from existing dest into stage
        if dest.is_dir():
            for pname in preserve_names:
                existing_p = dest / pname
                target_p = stage / pname
                if existing_p.exists() and not existing_p.is_symlink() and not target_p.exists():
                    if existing_p.is_dir():
                        shutil.copytree(existing_p, target_p)
                    else:
                        shutil.copy2(existing_p, target_p)

        if not dest.exists():
            os.replace(stage, dest)
            return

        # Fast path: atomic directory swap via rename (fails cleanly with PermissionError if anything holds a lock)
        try:
            os.rename(dest, backup)
        except OSError:
            # Directory or a child handle is held open (e.g. Electron / sidecar watcher): sync in-place safely
            _sync_directory_in_place(stage, dest, preserve_names=preserve_names)
            return

        try:
            os.rename(stage, dest)
        except Exception:
            # Roll back original directory immediately if moving stage into place failed
            if not dest.exists() and backup.exists():
                try:
                    os.rename(backup, dest)
                except OSError:
                    pass
            raise
    finally:
        if stage.exists():
            safe_rmtree(stage, ignore_errors=True)
        if backup.exists():
            safe_rmtree(backup, ignore_errors=True)


def read_windows_file_version(exe_path: Path) -> Optional[str]:
    """Read ProductVersion or FileVersion from a Windows PE binary via version.dll."""
    if os.name != "nt" or not exe_path.is_file():
        return None
    try:
        version_dll = ctypes.windll.version
        path_str = str(exe_path)
        dummy = ctypes.c_uint32(0)
        size = version_dll.GetFileVersionInfoSizeW(path_str, ctypes.byref(dummy))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(path_str, 0, size, buf):
            return None

        # First try StringFileInfo ProductVersion
        trans_ptr = ctypes.c_void_p()
        trans_len = ctypes.c_uint(0)
        if version_dll.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(trans_ptr), ctypes.byref(trans_len)):
            if trans_len.value >= 4:
                lang, codepage = ctypes.cast(trans_ptr, ctypes.POINTER(ctypes.c_uint16))[:2]
                for key in ("ProductVersion", "FileVersion"):
                    sub = f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\{key}"
                    val_ptr = ctypes.c_void_p()
                    val_len = ctypes.c_uint(0)
                    if version_dll.VerQueryValueW(buf, sub, ctypes.byref(val_ptr), ctypes.byref(val_len)):
                        val = ctypes.wstring_at(val_ptr, val_len.value).rstrip("\x00").strip()
                        if val:
                            return val

        # Fallback: VS_FIXEDFILEINFO
        ffi_ptr = ctypes.c_void_p()
        ffi_len = ctypes.c_uint(0)
        if version_dll.VerQueryValueW(buf, "\\", ctypes.byref(ffi_ptr), ctypes.byref(ffi_len)):
            ints = ctypes.cast(ffi_ptr, ctypes.POINTER(ctypes.c_uint32))
            ms = ints[2]
            ls = ints[3]
            return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None
    return None


def safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def find_git_exe() -> Optional[Path]:
    found = shutil.which("git")
    if found and safe_is_file(Path(found)):
        return Path(found)
    lapp = get_local_appdata()
    candidates = [
        lapp / "hermes" / "git" / "cmd" / "git.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "cmd" / "git.exe",
        lapp / "Programs" / "Git" / "cmd" / "git.exe",
    ]
    for c in candidates:
        if safe_is_file(c):
            return c
    return None


def find_node_exe() -> Optional[Path]:
    found = shutil.which("node")
    if found and safe_is_file(Path(found)):
        return Path(found)
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe",
        Path("D:/Program Files/nodejs/node.exe"),
        get_local_appdata() / "Programs" / "nodejs" / "node.exe",
    ]
    for c in candidates:
        if safe_is_file(c):
            return c
    return None


def find_python_for_pet() -> Optional[Path]:
    """Find a system Python 3.11-3.13 interpreter for initializing agy-pet's venv."""
    lapp = get_local_appdata()
    candidates: list[Path] = [
        lapp / "Programs" / "Python" / "Python312" / "python.exe",
        lapp / "Programs" / "Python" / "Python313" / "python.exe",
        lapp / "Programs" / "Python" / "Python311" / "python.exe",
    ]
    py_launcher = shutil.which("py")
    if py_launcher:
        for flag in ("-3.12", "-3.13", "-3.11"):
            try:
                out = subprocess.check_output(
                    [py_launcher, flag, "-c", "import sys; print(sys.executable)"],
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                ).decode("utf-8", errors="ignore").strip()
                if out and safe_is_file(Path(out)):
                    candidates.append(Path(out))
            except Exception:
                pass
    py_cmd = shutil.which("python")
    if py_cmd and safe_is_file(Path(py_cmd)):
        candidates.append(Path(py_cmd))

    seen: set[str] = set()
    unique: list[Path] = []
    for c in candidates:
        key = os.path.normcase(str(c))
        if key not in seen and safe_is_file(c):
            seen.add(key)
            unique.append(c)

    for exe in unique:
        try:
            out = subprocess.check_output(
                [str(exe), "-c", "import sys; print('OK' if (3,11) <= sys.version_info[:2] <= (3,13) else 'NO')"],
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).decode("utf-8", errors="ignore").strip()
            if out == "OK":
                return exe
        except Exception:
            continue
    return unique[0] if unique else None


def open_in_explorer(path: Path) -> None:
    target = path if path.exists() else path.parent
    if os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(target)])
