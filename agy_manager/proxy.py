"""Proxy auto-detection, SOCKS5 probe, requests session builder, and antigravity-proxy helpers."""

from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

from .paths import atomic_write_bytes, read_json
from .version import USER_AGENT

DEFAULT_PROXY_CANDIDATES = [20808, 7890, 7897, 7891, 10808, 10809, 1080, 8118]


def test_socks5_proxy(port: int, target_host: str = "oauth2.googleapis.com", target_port: int = 443, timeout: float = 2.0) -> bool:
    """Perform a real SOCKS5 CONNECT handshake with remote DNS to verify proxy connectivity."""
    if not (1 <= port <= 65535):
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(("127.0.0.1", port))
        sock.sendall(bytes([5, 1, 0]))
        resp = sock.recv(2)
        if len(resp) != 2 or resp[0] != 5 or resp[1] != 0:
            return False
        host_bytes = target_host.encode("ascii")
        req = bytes([5, 1, 0, 3, len(host_bytes)]) + host_bytes + target_port.to_bytes(2, "big")
        sock.sendall(req)
        reply = sock.recv(4)
        return len(reply) >= 2 and reply[0] == 5 and reply[1] == 0
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def read_windows_system_proxy_ports() -> list[int]:
    """Read local proxy ports configured in Windows HKCU Internet Settings."""
    if os.name != "nt":
        return []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if enabled != 1:
                return []
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            if not isinstance(server, str):
                return []
            ports: list[int] = []
            for m in re.finditer(r"(?:^|[;=])\s*(?:(?:https?|socks5h?)://)?(?:127\.0\.0\.1|localhost):(\d{1,5})(?=\s*(?:;|$))", server, re.IGNORECASE):
                p = int(m.group(1))
                if 1 <= p <= 65535 and p not in ports:
                    ports.append(p)
            return ports
    except Exception:
        return []


def detect_socks5_port(current_port: int = 0, candidates: Optional[list[int]] = None) -> Optional[int]:
    """Auto-detect the first working local SOCKS5 proxy port."""
    cand = list(candidates or DEFAULT_PROXY_CANDIDATES)
    ordered: list[int] = []
    for p in read_windows_system_proxy_ports() + ([current_port] if current_port else []) + cand:
        if 1 <= p <= 65535 and p not in ordered:
            ordered.append(p)
    for p in ordered:
        if test_socks5_proxy(p):
            return p
    return None


def build_http_session(proxy_mode: str = "auto", custom_proxy: str = "", detected_port: Optional[int] = None) -> requests.Session:
    """Create a requests.Session configured for GitHub API & downloads."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        }
    )
    proxy_url: Optional[str] = None
    mode = (proxy_mode or "auto").lower()
    if mode == "none" or mode == "direct":
        session.trust_env = False
        return session
    if mode == "custom" and custom_proxy.strip():
        proxy_url = custom_proxy.strip()
        if "://" not in proxy_url:
            proxy_url = f"socks5h://{proxy_url}"
    elif mode == "auto":
        port = detected_port
        if port:
            proxy_url = f"socks5h://127.0.0.1:{port}"
        else:
            sys_ports = read_windows_system_proxy_ports()
            if sys_ports:
                proxy_url = f"http://127.0.0.1:{sys_ports[0]}"
    if proxy_url:
        session.proxies.update({"http": proxy_url, "https": proxy_url})
    return session


@dataclass
class ProxyReleaseInfo:
    version: str
    major: int
    minor: int
    patch: int
    base_dir: Path
    package_dir: Path
    ide_dir: Path
    doctor_path: Path
    mother_config: Path
    patch_dll: Path


def resolve_local_proxy_release(base_dir: Path) -> Optional[ProxyReleaseInfo]:
    """Find the highest semver antigravity-proxy release under base_dir."""
    try:
        if not base_dir.is_dir():
            return None
        children = list(base_dir.iterdir())
    except OSError:
        return None
    found: list[ProxyReleaseInfo] = []
    for child in children:
        if not child.is_dir():
            continue
        m = re.match(r"^v(\d+)\.(\d+)\.(\d+)(?:[.-].*)?$", child.name)
        if not m:
            continue
        pkg = child / "ide-win-x64"
        ide = pkg / "ide"
        doctor = pkg / "doctor.ps1"
        dll = ide / "version.dll"
        cfg = ide / "config.json"
        if doctor.is_file() and dll.is_file() and cfg.is_file():
            found.append(
                ProxyReleaseInfo(
                    version=child.name,
                    major=int(m.group(1)),
                    minor=int(m.group(2)),
                    patch=int(m.group(3)),
                    base_dir=base_dir,
                    package_dir=pkg,
                    ide_dir=ide,
                    doctor_path=doctor,
                    mother_config=cfg,
                    patch_dll=dll,
                )
            )
    if not found:
        return None
    found.sort(key=lambda x: (x.major, x.minor, x.patch, x.version), reverse=True)
    return found[0]


def write_proxy_config_file(target_path: Path, mother_path: Path, port: int, host: str = "127.0.0.1") -> dict:
    """Update or initialize antigravity-proxy config.json with verified SOCKS5 settings."""
    if target_path.is_file():
        cfg = read_json(target_path, default={})
    elif mother_path.is_file():
        cfg = read_json(mother_path, default={})
    else:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("proxy", {})
    cfg.setdefault("timeout", {})
    if not isinstance(cfg["proxy"], dict):
        cfg["proxy"] = {}
    if not isinstance(cfg["timeout"], dict):
        cfg["timeout"] = {}
    cfg["proxy"]["host"] = host
    cfg["proxy"]["port"] = int(port)
    cfg["proxy"]["type"] = "socks5"
    cfg["timeout"]["connect"] = 15000
    cfg["timeout"]["send"] = 15000
    cfg["timeout"]["recv"] = 15000

    raw = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(target_path, raw)
    verify = read_json(target_path, default={})
    if (
        verify.get("proxy", {}).get("port") != int(port)
        or verify.get("timeout", {}).get("connect") != 15000
    ):
        raise RuntimeError(f"代理配置写入后校验失败：{target_path}")
    return verify
