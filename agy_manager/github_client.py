"""GitHub API client, Git Smart HTTP ref resolver, URL parser, SHA256SUMS verifier, and safe ZIP extractor."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlparse

import requests

from .paths import assert_plain_path, is_subpath, replace_directory_tree, safe_rmtree, sha256_file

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


def sanitize_github_token(raw_token: str) -> str:
    """Normalize a user-pasted GitHub token, stripping whitespace and accidental Bearer/token prefixes."""
    tok = (raw_token or "").strip()
    if not tok:
        return ""
    tok = re.sub(r"^(?:bearer|token)\s+", "", tok, flags=re.IGNORECASE).strip()
    # Remove embedded newlines/tabs if pasted from wrapped text
    tok = "".join(tok.split())
    return tok


def mask_github_token(raw_token: str) -> str:
    """Return a safe masked preview of a GitHub token for UI/logs."""
    tok = sanitize_github_token(raw_token)
    if not tok:
        return ""
    if len(tok) <= 10:
        return tok[:2] + "****"
    return f"{tok[:6]}...{tok[-4:]}"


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


def parse_git_info_refs(payload: bytes) -> tuple[dict[str, str], str]:
    """Parse Git Smart HTTP info/refs?service=git-upload-pack pkt-line response.

    Returns (refs_map, default_branch), where refs_map maps ref names (e.g. 'refs/heads/main')
    to 40-char lowercase hex commit SHAs.
    """
    refs: dict[str, str] = {}
    default_branch = ""
    i = 0
    n = len(payload)
    while i + 4 <= n:
        len_hex = payload[i : i + 4]
        try:
            pkt_len = int(len_hex, 16)
        except ValueError:
            break
        if pkt_len == 0:
            i += 4
            continue
        if pkt_len < 4 or i + pkt_len > n:
            break
        line = payload[i + 4 : i + pkt_len]
        i += pkt_len
        if line.startswith(b"#"):
            continue
        if b"\x00" in line:
            head_part, caps_part = line.split(b"\x00", 1)
            caps_str = caps_part.decode("utf-8", errors="ignore")
            m_sym = re.search(r"symref=HEAD:refs/heads/([^\s]+)", caps_str)
            if m_sym:
                default_branch = m_sym.group(1).strip()
        else:
            head_part = line
        text = head_part.decode("utf-8", errors="ignore").strip()
        parts = text.split(" ", 1)
        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{40}", parts[0]):
            refs[parts[1].strip()] = parts[0].lower()
    return refs, default_branch


def parse_expanded_assets_html(html: str, owner: str, repo: str, tag: str) -> list[dict[str, str]]:
    """Extract release asset names and download URLs from GitHub's expanded_assets HTML fragment."""
    assets: list[dict[str, str]] = []
    seen: set[str] = set()
    # Match href="/<owner>/<repo>/releases/download/<tag>/<filename>"
    pattern = re.compile(
        r'href="(/'
        + re.escape(owner)
        + r"/"
        + re.escape(repo)
        + r'/releases/download/[^"]+)"',
        re.IGNORECASE,
    )
    for m in pattern.finditer(html or ""):
        rel_href = m.group(1)
        if rel_href in seen:
            continue
        seen.add(rel_href)
        fname = unquote(rel_href.rsplit("/", 1)[-1])
        if fname:
            assets.append(
                {
                    "name": fname,
                    "browser_download_url": f"https://github.com{rel_href}",
                }
            )
    return assets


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
        self.token = sanitize_github_token(token)
        self.has_token = bool(self.token)
        if self.token:
            self.session.headers["Authorization"] = f"Bearer {self.token}"

    def _api_get(self, url: str, timeout: int = 20, retries: int = 2) -> requests.Response:
        """Perform a GitHub REST API GET with polite retry on transient 429/502/503/504."""
        last_resp: Optional[requests.Response] = None
        for attempt in range(retries + 1):
            resp = self.session.get(url, timeout=timeout)
            last_resp = resp
            if resp.status_code in (429, 502, 503, 504) and attempt < retries:
                retry_after = resp.headers.get("Retry-After")
                try:
                    delay = min(3.0, max(0.6, float(retry_after))) if retry_after else (0.8 * (attempt + 1))
                except ValueError:
                    delay = 0.8 * (attempt + 1)
                time.sleep(delay)
                continue
            return resp
        assert last_resp is not None
        return last_resp

    def _web_headers(self) -> dict[str, str]:
        """Headers for non-API github.com / codeload.github.com requests (avoid sending API Accept header)."""
        return {
            "Accept": "*/*",
            "User-Agent": str(self.session.headers.get("User-Agent") or "Antigravity-Plugin-Manager"),
        }

    def _is_throttled_or_ratelimited(self, resp: requests.Response) -> bool:
        if resp.status_code == 429:
            return True
        if resp.status_code == 403:
            if resp.headers.get("X-RateLimit-Remaining") == "0":
                return True
            body = (resp.text or "").lower()
            if "rate limit" in body or "throttled" in body or "secondary rate" in body:
                return True
        return False

    def get_repo_refs_http(self, owner: str, repo: str, timeout: int = 15) -> tuple[dict[str, str], str]:
        """Fetch branch/tag commit SHAs via Git Smart HTTP without consuming GitHub REST API quota."""
        url = f"https://github.com/{owner}/{repo}.git/info/refs?service=git-upload-pack"
        # First try unauthenticated for public repos (even if a user entered an invalid token)
        resp = self.session.get(url, headers={"Accept": "*/*", "Authorization": None}, timeout=timeout)  # type: ignore[dict-item]
        if resp.status_code in (401, 403, 404) and self.token:
            resp = self.session.get(
                url,
                headers={"Accept": "*/*", "Authorization": None},  # type: ignore[dict-item]
                auth=("x-access-token", self.token),
                timeout=timeout,
            )
        if resp.status_code != 200:
            raise RuntimeError(f"Git Smart HTTP refs 返回 HTTP {resp.status_code}")
        return parse_git_info_refs(resp.content)

    def check_rate_limit(self, timeout: int = 15) -> dict[str, Any]:
        """Verify GitHub connectivity, current token validity, and remaining REST API quota."""
        resp = self.session.get("https://api.github.com/rate_limit", timeout=timeout)
        if resp.status_code == 401:
            return {
                "ok": False,
                "authenticated": False,
                "token_configured": self.has_token,
                "token_valid": False,
                "login": "",
                "limit": 0,
                "remaining": 0,
                "reset_at": "",
                "error": "GitHub Token 无效或已过期（HTTP 401 Bad credentials）。",
            }
        if resp.status_code >= 400:
            return {
                "ok": False,
                "authenticated": self.has_token,
                "token_configured": self.has_token,
                "token_valid": False,
                "login": "",
                "limit": 0,
                "remaining": 0,
                "reset_at": "",
                "error": f"查询 GitHub 配额失败：HTTP {resp.status_code} - {resp.text[:160]}",
            }
        data = resp.json()
        core = (data.get("resources") or {}).get("core") or data.get("rate") or {}
        limit = int(core.get("limit") or 0)
        remaining = int(core.get("remaining") or 0)
        reset_ts = int(core.get("reset") or 0)
        reset_at = (
            datetime.fromtimestamp(reset_ts, tz=timezone.utc).astimezone().strftime("%H:%M:%S")
            if reset_ts
            else ""
        )
        login = ""
        if self.has_token:
            u_resp = self.session.get("https://api.github.com/user", timeout=timeout)
            if u_resp.ok:
                login = str(u_resp.json().get("login") or "")
        return {
            "ok": True,
            "authenticated": self.has_token and limit > 60,
            "token_configured": self.has_token,
            "token_valid": self.has_token and limit > 60,
            "login": login,
            "limit": limit,
            "remaining": remaining,
            "reset_at": reset_at,
            "error": "",
        }

    def get_repo_info(self, owner: str, repo: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}"
        resp = self._api_get(url, timeout=timeout)
        if resp.ok:
            return resp.json()
        if self._is_throttled_or_ratelimited(resp):
            # Fallback to Git Smart HTTP to at least discover default branch for public repos
            try:
                refs, default_branch = self.get_repo_refs_http(owner, repo, timeout=timeout)
                if refs:
                    return {
                        "full_name": f"{owner}/{repo}",
                        "default_branch": default_branch or ("main" if "refs/heads/main" in refs else "master"),
                        "description": "",
                        "stargazers_count": 0,
                        "html_url": f"https://github.com/{owner}/{repo}",
                    }
            except Exception:
                pass
        self._raise_friendly(resp, f"获取仓库信息 {owner}/{repo}")
        return resp.json()

    def get_branch_commit(self, owner: str, repo: str, branch: str, timeout: int = 20) -> dict[str, Any]:
        """Resolve latest commit SHA for owner/repo@branch avoiding GitHub's throttled /commits/ endpoint."""
        target_branch = (branch or "").strip() or "main"

        # 1. Prefer Git Smart HTTP ref discovery: zero REST API quota usage & immune to /commits/ HTTP 429 throttling
        try:
            refs, default_branch = self.get_repo_refs_http(owner, repo, timeout=min(timeout, 15))
            ref_key = f"refs/heads/{target_branch}"
            if ref_key in refs:
                return {"sha": refs[ref_key], "source": "git-http"}
            # Allow tag or exact ref fallback if caller passed a tag name
            tag_key = f"refs/tags/{target_branch}"
            if tag_key in refs:
                return {"sha": refs[tag_key], "source": "git-http-tag"}
            if target_branch == "HEAD" and "HEAD" in refs:
                return {"sha": refs["HEAD"], "source": "git-http-head"}
            if not branch and default_branch and f"refs/heads/{default_branch}" in refs:
                return {"sha": refs[f"refs/heads/{default_branch}"], "source": "git-http"}
        except Exception:
            pass

        # 2. Fallback to Git Data Refs API (/git/ref/heads/{branch}), which is not throttled like /commits/
        ref_url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/heads/{target_branch}"
        resp_ref = self._api_get(ref_url, timeout=timeout, retries=1)
        if resp_ref.ok:
            data = resp_ref.json()
            sha = str(((data.get("object") or {}).get("sha")) or "")
            if sha:
                return {"sha": sha, "source": "api-git-ref"}
        elif resp_ref.status_code == 401:
            self._raise_friendly(resp_ref, f"获取分支最新提交 {owner}/{repo}@{target_branch}")

        # 3. Fallback to Branches API (/branches/{branch})
        br_url = f"https://api.github.com/repos/{owner}/{repo}/branches/{target_branch}"
        resp_br = self._api_get(br_url, timeout=timeout, retries=1)
        if resp_br.ok:
            data = resp_br.json()
            sha = str(((data.get("commit") or {}).get("sha")) or "")
            if sha:
                return {"sha": sha, "source": "api-branch"}
        elif resp_br.status_code == 401:
            self._raise_friendly(resp_br, f"获取分支最新提交 {owner}/{repo}@{target_branch}")

        # 4. Final fallback to classic /commits/{branch}
        url = f"https://api.github.com/repos/{owner}/{repo}/commits/{target_branch}"
        resp = self._api_get(url, timeout=timeout, retries=2)
        self._raise_friendly(resp, f"获取分支最新提交 {owner}/{repo}@{target_branch}")
        return resp.json()

    def _get_release_web_fallback(self, owner: str, repo: str, tag: str, timeout: int = 20) -> Optional[dict[str, Any]]:
        """Resolve release assets via github.com/releases/expanded_assets without consuming API quota."""
        exp_url = f"https://github.com/{owner}/{repo}/releases/expanded_assets/{tag}"
        resp = self.session.get(
            exp_url,
            headers={"Accept": "text/html,*/*", "Authorization": None},  # type: ignore[dict-item]
            timeout=timeout,
        )
        if resp.status_code == 404:
            return None
        if not resp.ok:
            return None
        assets = parse_expanded_assets_html(resp.text, owner, repo, tag)
        return {"tag_name": tag, "assets": assets, "source": "web-fallback"}

    def get_latest_release(self, owner: str, repo: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        resp = self._api_get(url, timeout=timeout, retries=1)
        if resp.ok:
            return resp.json()
        if self._is_throttled_or_ratelimited(resp):
            # Web fallback: follow redirect from /releases/latest to /releases/tag/<tag>
            try:
                web_resp = self.session.get(
                    f"https://github.com/{owner}/{repo}/releases/latest",
                    headers={"Accept": "text/html,*/*", "Authorization": None},  # type: ignore[dict-item]
                    allow_redirects=False,
                    timeout=timeout,
                )
                loc = web_resp.headers.get("Location") or ""
                m = re.search(r"/releases/tag/([^/?#]+)", loc)
                if m:
                    tag = unquote(m.group(1))
                    fallback = self._get_release_web_fallback(owner, repo, tag, timeout=timeout)
                    if fallback is not None:
                        return fallback
                    return {"tag_name": tag, "assets": [], "source": "web-redirect"}
            except Exception:
                pass
        self._raise_friendly(resp, f"获取最新 Release {owner}/{repo}")
        return resp.json()

    def get_release_by_tag(self, owner: str, repo: str, tag: str, timeout: int = 20) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        resp = self._api_get(url, timeout=timeout, retries=1)
        if resp.ok:
            return resp.json()
        if self._is_throttled_or_ratelimited(resp):
            try:
                fallback = self._get_release_web_fallback(owner, repo, tag, timeout=timeout)
                if fallback is not None:
                    return fallback
            except Exception:
                pass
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
        strip_auth_header: bool = False,
    ) -> str:
        """Stream-download URL to dest_path, optionally verify SHA256, return actual SHA256 (UPPER)."""
        target = assert_plain_path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".dl-{os.getpid()}-{target.name}.part"
        req_headers: dict[str, Any] = {}
        if strip_auth_header:
            req_headers["Authorization"] = None
            req_headers["Accept"] = "*/*"
        try:
            with self.session.get(url, headers=req_headers or None, stream=True, timeout=timeout) as resp:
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

    def download_repo_zip(
        self,
        owner: str,
        repo: str,
        branch: str,
        zip_path: Path,
        *,
        log: Optional[LogFn] = None,
    ) -> str:
        """Download repository branch ZIP preferring codeload.github.com (no REST API quota) with API fallback."""
        codeload_url = f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{branch}"
        try:
            return self.download_file(codeload_url, zip_path, log=log, strip_auth_header=True)
        except Exception:
            api_zip_url = f"https://api.github.com/repos/{owner}/{repo}/zipball/{branch}"
            return self.download_file(api_zip_url, zip_path, log=log)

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
        with tempfile.TemporaryDirectory(prefix="agy-gh-") as tmp_root_str:
            tmp_root = Path(tmp_root_str)
            zip_file = tmp_root / f"{repo}.zip"
            if log:
                log(f"正在从 GitHub 下载 {owner}/{repo} ({branch}) 源码压缩包...")
            self.download_repo_zip(owner, repo, branch, zip_file, log=log)
            extracted_root = safe_extract_zip(zip_file, tmp_root / "extract")

            replace_directory_tree(extracted_root, target, preserve_names=preserve_subdirs)
        return target

    def _raise_friendly(self, resp: requests.Response, action: str) -> None:
        if resp.status_code == 401:
            raise RuntimeError(f"{action}失败：GitHub Token 无效或已过期（HTTP 401），请在设置中重新保存或清空 Token。")
        if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
            if self.has_token:
                raise RuntimeError(f"{action}失败：当前 GitHub Token 配额已用尽（HTTP 403），请稍后再试。")
            raise RuntimeError(f"{action}失败：GitHub API 匿名限流已用尽（60次/小时），请在设置中填入 GitHub Token 并点击“保存设置”。")
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            hint = f"建议 {retry_after} 秒后重试" if retry_after else "请稍后再试或在设置中保存有效 GitHub Token"
            raise RuntimeError(f"{action}失败：GitHub 接口触发临时限流（HTTP 429），{hint}。")
        if resp.status_code == 404:
            raise RuntimeError(f"{action}失败：目标仓库、分支或 Release 不存在（HTTP 404）。")
        if resp.status_code >= 400:
            raise RuntimeError(f"{action}失败：HTTP {resp.status_code} - {resp.text[:200]}")
