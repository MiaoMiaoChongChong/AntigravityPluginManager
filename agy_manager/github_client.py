"""GitHub API client, URL parser, SHA256SUMS verifier, and safe ZIP extractor (no git.exe required)."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from .paths import assert_plain_path, is_subpath, safe_rmtree, sha256_file

LogFn = Callable[[str], None]


@dataclass
class GitHubRef:
    owner: str
    repo: str
    branch: str = ""
    subdir: str = ""
    raw_file_path: str = ""
    original_url: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


def parse_github_url(raw_input: str) -> GitHubRef:
    """Parse owner/repo, full GitHub repo URL, tree URL, or blob/raw file URL."""
    text = (raw_input or "").strip()
    if not text:
        raise ValueError("请输入 GitHub 仓库地址或 owner/repo。")

    # Shorthand: owner/repo or owner/repo@branch
    if "://" not in text and not text.lower().startswith("github.com/"):
        branch = ""
        if "@" in text:
            text, branch = text.split("@", 1)
        m = re.match(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", text)
        if not m:
            raise ValueError(f"无法识别 GitHub 地址格式：{raw_input}")
        return GitHubRef(owner=m.group(1), repo=m.group(2), branch=branch.strip(), original_url=raw_input)

    if text.lower().startswith("github.com/"):
        text = "https://" + text

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.strip("/").split("/") if p]

    if host == "raw.githubusercontent.com":
        if len(parts) < 4:
            raise ValueError(f"无效的 raw.githubusercontent.com 地址：{raw_input}")
        owner, repo, branch = parts[0], parts[1], parts[2]
        raw_path = "/".join(parts[3:])
        return GitHubRef(owner=owner, repo=repo, branch=branch, raw_file_path=raw_path, original_url=raw_input)

    if host not in ("github.com", "www.github.com"):
        raise ValueError(f"目前仅支持 GitHub 地址（github.com / raw.githubusercontent.com）：{raw_input}")

    if len(parts) < 2:
        raise ValueError(f"GitHub 地址缺少仓库名：{raw_input}")

    owner = parts[0]
    repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
    branch = ""
    subdir = ""
    raw_file_path = ""

    if len(parts) >= 4 and parts[2] == "tree":
        branch = parts[3]
        if len(parts) > 4:
            subdir = "/".join(parts[4:])
    elif len(parts) >= 5 and parts[2] == "blob":
        branch = parts[3]
        raw_file_path = "/".join(parts[4:])

    return GitHubRef(
        owner=owner,
        repo=repo,
        branch=branch,
        subdir=subdir,
        raw_file_path=raw_file_path,
        original_url=raw_input,
    )


def parse_sha256sums(text: str, filename: str) -> Optional[str]:
    """Extract expected SHA256 hex digest for filename from SHA256SUMS.txt content."""
    pattern = re.compile(rf"^\s*([a-fA-F0-9]{{64}})\s+\*?{re.escape(filename)}\s*$", re.MULTILINE)
    m = pattern.search(text or "")
    return m.group(1).upper() if m else None


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Safely extract a ZIP archive preventing zip-slip path traversal; return unwrapped root dir."""
    dest = assert_plain_path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest / member.filename).resolve()
            if not is_subpath(member_path, dest) and os.path.normcase(str(member_path)) != os.path.normcase(str(dest)):
                raise ValueError(f"压缩包包含越界路径：{member.filename}")
        zf.extractall(dest)

    children = list(dest.iterdir())
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return dest


class GitHubClient:
    def __init__(self, session: requests.Session, token: str = ""):
        self.session = session
        if token and token.strip():
            self.session.headers["Authorization"] = f"Bearer {token.strip()}"

    def get_repo_info(self, owner: str, repo: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}"
        resp = self.session.get(url, timeout=timeout)
        self._raise_friendly(resp, f"获取仓库信息 {owner}/{repo}")
        return resp.json()

    def get_branch_commit(self, owner: str, repo: str, branch: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}/commits/{branch}"
        resp = self.session.get(url, timeout=timeout)
        self._raise_friendly(resp, f"获取分支最新提交 {owner}/{repo}@{branch}")
        return resp.json()

    def get_latest_release(self, owner: str, repo: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        resp = self.session.get(url, timeout=timeout)
        self._raise_friendly(resp, f"获取最新 Release {owner}/{repo}")
        return resp.json()

    def get_release_by_tag(self, owner: str, repo: str, tag: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        resp = self.session.get(url, timeout=timeout)
        self._raise_friendly(resp, f"获取 Release {owner}/{repo}@{tag}")
        return resp.json()

    def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        expected_sha256: Optional[str] = None,
        timeout: int = 180,
        log: Optional[LogFn] = None,
    ) -> str:
        """Stream-download URL to dest_path, optionally verify SHA256, return actual SHA256 (UPPER)."""
        target = assert_plain_path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".dl-{os.getpid()}-{target.name}.part"
        try:
            with self.session.get(url, stream=True, timeout=timeout) as resp:
                self._raise_friendly(resp, f"下载 {url}")
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                last_pct = -1
                with tmp.open("wb") as f:
                    for chunk in resp.iter_content(chunk_size=128 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if log and total > 0:
                            pct = int(downloaded * 100 / total)
                            if pct >= last_pct + 20:
                                last_pct = pct
                                log(f"  下载进度：{pct}% ({downloaded // 1024} KB / {total // 1024} KB)")
            actual = sha256_file(tmp) or ""
            if expected_sha256 and actual.upper() != expected_sha256.upper():
                raise RuntimeError(f"SHA256 校验失败：期望 {expected_sha256.upper()}，实际 {actual.upper()}")
            os.replace(tmp, target)
            return actual
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def download_repo_archive(
        self,
        owner: str,
        repo: str,
        branch: str,
        dest_dir: Path,
        *,
        preserve_subdirs: tuple[str, ...] = (".venv", "downloads", ".git"),
        log: Optional[LogFn] = None,
    ) -> Path:
        """Download GitHub repo ZIP archive and replace dest_dir contents while preserving runtime dirs."""
        target = assert_plain_path(dest_dir)
        zip_url = f"https://api.github.com/repos/{owner}/{repo}/zipball/{branch}"
        with tempfile.TemporaryDirectory(prefix="agy-gh-") as tmp_root_str:
            tmp_root = Path(tmp_root_str)
            zip_file = tmp_root / f"{repo}.zip"
            if log:
                log(f"正在从 GitHub 下载 {owner}/{repo} ({branch}) 源码压缩包...")
            self.download_file(zip_url, zip_file, log=log)
            extracted_root = safe_extract_zip(zip_file, tmp_root / "extract")

            # Preserve local runtime folders (like .venv, downloads) if updating in-place
            preserved_map: dict[str, Path] = {}
            preserve_stage = tmp_root / "preserved"
            preserve_stage.mkdir(parents=True, exist_ok=True)
            if target.is_dir():
                for name in preserve_subdirs:
                    existing_sub = target / name
                    if existing_sub.exists() and not existing_sub.is_symlink():
                        staged = preserve_stage / name
                        shutil.move(str(existing_sub), str(staged))
                        preserved_map[name] = staged
                safe_rmtree(target)

            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(extracted_root, target, dirs_exist_ok=True)

            for name, staged in preserved_map.items():
                restored = target / name
                if restored.exists():
                    safe_rmtree(restored)
                shutil.move(str(staged), str(restored))
        return target

    @staticmethod
    def _raise_friendly(resp: requests.Response, action: str) -> None:
        if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
            raise RuntimeError(f"{action}失败：GitHub API 匿名限流已用尽，可在设置中填写 GitHub Token 或稍后再试。")
        if resp.status_code == 404:
            raise RuntimeError(f"{action}失败：目标仓库、分支或 Release 不存在（HTTP 404）。")
        if resp.status_code >= 400:
            raise RuntimeError(f"{action}失败：HTTP {resp.status_code} - {resp.text[:200]}")
