"""Unified check, download, install, update, uninstall, external JSON feed, and GitHub repo inspector."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .asar_utils import is_localized_asar, normalize_version, read_asar_package_version
from .catalog import (
    BUILTIN_PLUGINS,
    BuiltinPluginSpec,
    load_registry,
    normalize_feed_document,
    parse_plugin_manifest,
    remove_custom_item,
    save_registry,
    upsert_custom_item,
    upsert_feed,
    utc_now_iso,
)
from .github_client import GitHubClient, parse_github_url, parse_sha256sums, safe_extract_zip
from .paths import (
    AppPaths,
    assert_plain_path,
    atomic_write_bytes,
    find_git_exe,
    is_reparse_point,
    is_subpath,
    read_windows_file_version,
    replace_directory_tree,
    safe_rmtree,
    sha256_file,
)
from .proxy import resolve_local_proxy_release

LogFn = Callable[[str], None]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _builtin_by_id(plugin_id: str) -> BuiltinPluginSpec:
    for spec in BUILTIN_PLUGINS:
        if spec.id == plugin_id:
            return spec
    raise ValueError(f"未知内置组件：{plugin_id}")


def get_builtin_source_dir(paths: AppPaths, plugin_id: str) -> Path:
    mapping = {
        "localization": paths.scratch_dir / "Antigravity-Chinese-Localization",
    }
    if plugin_id not in mapping:
        raise ValueError(f"组件 {plugin_id} 不使用源码仓库目录。")
    return mapping[plugin_id]


def read_local_repo_sha(repo_dir: Path, registry_sha: str = "") -> str:
    """Detect local repo commit SHA via .agy-commit-sha, registry, or git rev-parse."""
    marker = repo_dir / ".agy-commit-sha"
    if marker.is_file():
        val = marker.read_text(encoding="utf-8", errors="ignore").strip()
        if val:
            return val
    if (repo_dir / ".git").exists():
        git_exe = find_git_exe()
        if git_exe:
            try:
                out = subprocess.check_output(
                    [str(git_exe), "-C", str(repo_dir), "rev-parse", "HEAD"],
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=CREATE_NO_WINDOW,
                ).decode("utf-8", errors="ignore").strip()
                if out:
                    return out
            except Exception:
                pass
    return registry_sha or ""


def write_local_repo_sha(repo_dir: Path, sha: str) -> None:
    if sha and repo_dir.is_dir():
        atomic_write_bytes(repo_dir / ".agy-commit-sha", (sha.strip() + "\n").encode("utf-8"))


def find_local_localization_patch(cn_dir: Path, client_version: str) -> Optional[dict[str, Any]]:
    """Find best local localized app.asar.ready patch matching client_version."""
    candidates: list[dict[str, Any]] = []

    def _add_candidate(file_path: Path) -> None:
        if not file_path.is_file():
            return
        if not is_localized_asar(file_path):
            return
        candidates.append(
            {
                "path": str(file_path),
                "version": normalize_version(read_asar_package_version(file_path)),
                "size": file_path.stat().st_size,
            }
        )

    _add_candidate(cn_dir / "app.asar.ready")
    dl_dir = cn_dir / "downloads"
    try:
        entries = list(dl_dir.iterdir()) if dl_dir.is_dir() else []
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_file() and (entry.name.endswith(".asar") or entry.name.endswith(".ready")):
            _add_candidate(entry)
        elif entry.is_dir() and not entry.name.startswith("."):
            for fname in ("app.asar.ready", "app.asar"):
                sub = entry / fname
                if sub.is_file():
                    _add_candidate(sub)
                    break

    norm_client = normalize_version(client_version)
    if not candidates:
        return None
    for c in candidates:
        if norm_client and c["version"] == norm_client:
            c["is_match"] = True
            return c
    candidates.sort(key=lambda x: x["version"], reverse=True)
    candidates[0]["is_match"] = False
    return candidates[0]


def get_client_version(paths: AppPaths) -> str:
    asar_ver = read_asar_package_version(paths.app_asar)
    if asar_ver:
        return normalize_version(asar_ver)
    exe_ver = read_windows_file_version(paths.antigravity_exe)
    return normalize_version(exe_ver)


def get_builtin_local_status(paths: AppPaths) -> list[dict[str, Any]]:
    """Read local installation status of built-in core patches (Proxy + Localization) without network."""
    reg = load_registry(paths)
    builtin_meta = reg.get("builtin", {})
    client_ver = get_client_version(paths)
    rows: list[dict[str, Any]] = []

    for spec in BUILTIN_PLUGINS:
        meta = builtin_meta.get(spec.id, {})
        installed = False
        local_ver = "未安装"
        detail = ""
        deployed = False

        if spec.id == "proxy":
            rel = resolve_local_proxy_release(paths.proxy_base_dir)
            if rel:
                installed = True
                local_ver = rel.version
                active_dll = paths.antigravity_dir / "version.dll"
                deployed = active_dll.is_file() and (sha256_file(active_dll) == sha256_file(rel.patch_dll))
                detail = "已部署到客户端" if deployed else "已下载待修复部署"
        elif spec.id == "localization":
            cn_dir = get_builtin_source_dir(paths, "localization")
            if cn_dir.is_dir():
                sha = read_local_repo_sha(cn_dir, meta.get("sha", ""))
                installed = True
                local_ver = sha[:7] if sha else "已下载"
            patch = find_local_localization_patch(cn_dir, client_ver) if cn_dir.is_dir() else None
            deployed = is_localized_asar(paths.app_asar)
            if deployed:
                detail = f"客户端 v{client_ver or '?'} 已汉化"
            elif patch and patch.get("is_match"):
                detail = f"补丁 v{patch['version']} 已就绪（待修复部署）"
            elif patch:
                detail = f"本地补丁 v{patch['version']} 与客户端 v{client_ver or '?'} 不匹配"
            else:
                detail = "尚未下载匹配汉化包"

        rows.append(
            {
                "id": spec.id,
                "name": spec.name,
                "category": spec.category,
                "repo": spec.repo,
                "branch": spec.branch,
                "description": spec.description,
                "homepage": spec.homepage,
                "needs_restart": spec.needs_restart,
                "installed": installed,
                "deployed": deployed,
                "local_version": local_ver,
                "remote_version": meta.get("last_remote", ""),
                "update_available": bool(meta.get("update_available", False)),
                "detail": detail,
                "builtin": True,
            }
        )
    return rows


def download_localization_patch_for_version(
    paths: AppPaths,
    gh: GitHubClient,
    client_ver: str,
    *,
    log: LogFn,
) -> Optional[dict[str, Any]]:
    """Fetch and verify prebuilt app.asar.ready matching client_ver from GitHub Releases."""
    norm_ver = normalize_version(client_ver)
    if not norm_ver:
        return None
    spec = _builtin_by_id("localization")
    owner, repo = spec.repo.split("/", 1)
    src_dir = get_builtin_source_dir(paths, "localization")
    ver_tag = f"v{norm_ver}"
    log(f"[汉化] 正在查询客户端 {ver_tag} 对应的预制汉化 Release...")
    try:
        cn_rel = gh.get_release_by_tag(owner, repo, ver_tag)
    except Exception as exc:
        log(f"[汉化] 暂未找到匹配 {ver_tag} 的预制 Release：{exc}")
        return None

    assets = cn_rel.get("assets") or []
    ready_asset = next((a for a in assets if a.get("name") == "app.asar.ready"), None)
    sums_asset = next((a for a in assets if a.get("name") == "SHA256SUMS.txt"), None)
    if not ready_asset:
        log(f"[汉化] Release {ver_tag} 中没有 app.asar.ready 资产。")
        return None

    expected_sha = None
    if sums_asset:
        try:
            resp = gh.session.get(
                sums_asset["browser_download_url"],
                headers={"Accept": "*/*", "Authorization": None},  # type: ignore[dict-item]
                timeout=20,
            )
            if resp.ok:
                expected_sha = parse_sha256sums(resp.text, "app.asar.ready")
        except Exception:
            expected_sha = None

    dl_path = assert_plain_path(src_dir / "downloads" / ver_tag / "app.asar.ready")
    actual = gh.download_file(
        ready_asset["browser_download_url"],
        dl_path,
        expected_sha256=expected_sha,
        log=log,
        strip_auth_header=True,
    )
    actual_ver = normalize_version(read_asar_package_version(dl_path))
    if actual_ver != norm_ver or not is_localized_asar(dl_path):
        try:
            dl_path.unlink()
        except OSError:
            pass
        raise RuntimeError(
            f"下载的 {ver_tag}/app.asar.ready 校验异常（包内版本={actual_ver or '未知'}，需={norm_ver}），已丢弃。"
        )
    log(f"[汉化] 已下载并校验 {ver_tag}/app.asar.ready（SHA256={actual[:16]}...）")
    return {
        "path": str(dl_path),
        "version": actual_ver,
        "size": dl_path.stat().st_size,
        "sha256": actual,
        "is_match": True,
    }


def check_plugin_updates(paths: AppPaths, gh: GitHubClient, ids: Optional[list[str]], log: LogFn) -> list[dict[str, Any]]:
    """Check remote updates for built-in core patches and custom imported plugins (read-only)."""
    reg = load_registry(paths)
    builtin_meta = reg.setdefault("builtin", {})
    custom_items: list[dict[str, Any]] = reg.get("custom", [])
    results: list[dict[str, Any]] = []
    commit_cache: dict[tuple[str, str, str], str] = {}
    client_ver = get_client_version(paths)

    def _cached_branch_sha(owner: str, repo: str, branch: str) -> str:
        key = (owner.lower(), repo.lower(), branch)
        if key not in commit_cache:
            commit = gh.get_branch_commit(owner, repo, branch)
            commit_cache[key] = str(commit.get("sha") or "")
        return commit_cache[key]

    target_builtins = [s for s in BUILTIN_PLUGINS if (not ids or s.id in ids)]
    for spec in target_builtins:
        try:
            owner, repo = spec.repo.split("/", 1)
            if spec.id == "proxy":
                rel_local = resolve_local_proxy_release(paths.proxy_base_dir)
                local_ver = rel_local.version if rel_local else "(未安装)"
                rel_remote = gh.get_latest_release(owner, repo)
                remote_ver = str(rel_remote.get("tag_name") or "")
                upd = bool(remote_ver and local_ver != remote_ver)
                builtin_meta.setdefault(spec.id, {}).update(
                    {"last_remote": remote_ver, "update_available": upd, "checked_at": utc_now_iso()}
                )
                status = "已是最新" if not upd else ("可安装" if not rel_local else "有新版本")
                results.append({"id": spec.id, "name": spec.name, "local": local_ver, "remote": remote_ver, "update_available": upd, "status": status})
                log(f"[检查] {spec.name}: 本地={local_ver}, 远端={remote_ver} -> {status}")
            else:
                src_dir = get_builtin_source_dir(paths, spec.id)
                local_full = read_local_repo_sha(src_dir, builtin_meta.get(spec.id, {}).get("sha", ""))
                local_short = local_full[:7] if local_full else "(未下载)"
                remote_full = _cached_branch_sha(owner, repo, spec.branch)
                remote_short = remote_full[:7] if remote_full else "(未知)"
                upd = bool(remote_full and local_full != remote_full)

                # Also check if client version needs a matching prebuilt release patch that is already published
                patch_note = ""
                if client_ver:
                    local_patch = find_local_localization_patch(src_dir, client_ver) if src_dir.is_dir() else None
                    if not (local_patch and local_patch.get("is_match")):
                        try:
                            cn_rel = gh.get_release_by_tag(owner, repo, f"v{client_ver}")
                            if any(a.get("name") == "app.asar.ready" for a in (cn_rel.get("assets") or [])):
                                upd = True
                                patch_note = f"（已发布 v{client_ver} 预制汉化包）"
                        except Exception:
                            pass

                builtin_meta.setdefault(spec.id, {}).update(
                    {"last_remote": remote_short, "update_available": upd, "checked_at": utc_now_iso()}
                )
                status = (
                    f"有可用更新{patch_note}"
                    if upd and patch_note
                    else ("已是最新" if not upd else ("可下载安装" if not local_full else "有新提交"))
                )
                results.append({"id": spec.id, "name": spec.name, "local": local_short, "remote": remote_short, "update_available": upd, "status": status})
                log(f"[检查] {spec.name}: 本地={local_short}, 远端={remote_short} -> {status}")
        except Exception as exc:
            log(f"[检查失败] {spec.name}: {exc}")
            results.append({"id": spec.id, "name": spec.name, "local": "?", "remote": "?", "update_available": False, "status": f"检查失败：{exc}"})

    for item in custom_items:
        if ids and item.get("id") not in ids:
            continue
        try:
            owner, repo = item["repo"].split("/", 1)
            branch = item.get("branch") or "main"
            remote_full = _cached_branch_sha(owner, repo, branch)
            remote_short = remote_full[:7]
            local_full = item.get("installed_sha") or ""
            local_short = local_full[:7] if local_full else "(未安装)"
            upd = bool(remote_full and local_full != remote_full)
            item["last_remote_sha"] = remote_full
            item["update_available"] = upd
            item["checked_at"] = utc_now_iso()
            status = "已是最新" if not upd else "有新提交"
            results.append({"id": item["id"], "name": item.get("name", item["repo"]), "local": local_short, "remote": remote_short, "update_available": upd, "status": status})
            log(f"[检查] {item.get('name', item['repo'])}: 本地={local_short}, 远端={remote_short} -> {status}")
        except Exception as exc:
            log(f"[检查失败] {item.get('name', item.get('repo'))}: {exc}")
            results.append({"id": item.get("id"), "name": item.get("name", ""), "local": "?", "remote": "?", "update_available": False, "status": f"检查失败：{exc}"})

    save_registry(paths, reg)
    return results


def install_or_update_builtin(
    paths: AppPaths,
    gh: GitHubClient,
    plugin_id: str,
    *,
    force: bool = False,
    log: LogFn,
) -> dict[str, Any]:
    """Download/update Proxy or Localization built-in component (skips if already up-to-date unless force=True)."""
    spec = _builtin_by_id(plugin_id)
    owner, repo = spec.repo.split("/", 1)
    reg = load_registry(paths)
    builtin_meta = reg.setdefault("builtin", {})

    if plugin_id == "proxy":
        log(f"[代理] 查询最新 Release：{spec.repo}")
        rel = gh.get_latest_release(owner, repo)
        tag = str(rel.get("tag_name") or "")
        local_rel = resolve_local_proxy_release(paths.proxy_base_dir)
        if not force and local_rel and tag and local_rel.version == tag:
            builtin_meta["proxy"] = {
                "version": tag,
                "last_remote": tag,
                "update_available": False,
                "updated_at": builtin_meta.get("proxy", {}).get("updated_at") or utc_now_iso(),
            }
            save_registry(paths, reg)
            log(f"[跳过] 代理补丁已是最新版本 ({tag})，无需重复下载。")
            return {"id": "proxy", "version": tag, "skipped": True, "needs_restart": False, "status": f"已是最新 ({tag})"}

        assets = rel.get("assets") or []
        zip_asset = next((a for a in assets if re.match(r"^antigravity-proxy-.*-ide-win-x64\.zip$", str(a.get("name", "")))), None)
        sums_asset = next((a for a in assets if a.get("name") == "SHA256SUMS.txt"), None)
        if not zip_asset:
            raise RuntimeError(f"Release {tag} 中未找到 ide-win-x64.zip 资产。")

        expected_sha = None
        if sums_asset:
            resp = gh.session.get(
                sums_asset["browser_download_url"],
                headers={"Accept": "*/*", "Authorization": None},  # type: ignore[dict-item]
                timeout=20,
            )
            if resp.ok:
                expected_sha = parse_sha256sums(resp.text, zip_asset["name"])

        dest_ide = assert_plain_path(paths.proxy_base_dir / tag / "ide-win-x64")
        with tempfile.TemporaryDirectory(prefix="agy-proxy-dl-") as tmp_str:
            tmp_dir = Path(tmp_str)
            zip_path = tmp_dir / zip_asset["name"]
            log(f"[代理] 下载 {zip_asset['name']} ({tag})...")
            actual_sha = gh.download_file(
                zip_asset["browser_download_url"],
                zip_path,
                expected_sha256=expected_sha,
                log=log,
                strip_auth_header=True,
            )
            if expected_sha:
                log(f"[代理] SHA256 校验通过：{actual_sha}")
            src_root = safe_extract_zip(zip_path, tmp_dir / "extracted")
            replace_directory_tree(src_root, dest_ide)

        if not (dest_ide / "doctor.ps1").is_file() or not (dest_ide / "ide" / "version.dll").is_file():
            raise RuntimeError(f"解压后的代理包结构不完整：{dest_ide}")

        builtin_meta["proxy"] = {
            "version": tag,
            "last_remote": tag,
            "update_available": False,
            "updated_at": utc_now_iso(),
        }
        save_registry(paths, reg)
        log(f"[代理] 已下载并就绪：{dest_ide}（请在“一键修复与重启”中部署到客户端）")
        return {"id": "proxy", "version": tag, "needs_restart": True, "status": f"已更新至 {tag}（待修复部署）"}

    # Localization
    src_dir = get_builtin_source_dir(paths, "localization")
    local_sha = read_local_repo_sha(src_dir, builtin_meta.get("localization", {}).get("sha", ""))
    remote_sha = ""
    src_updated = False
    try:
        commit = gh.get_branch_commit(owner, repo, spec.branch)
        remote_sha = str(commit.get("sha") or "")
        if not force and src_dir.is_dir() and remote_sha and local_sha == remote_sha:
            log(f"[跳过] 汉化仓库源码已是最新 ({local_sha[:7]})，跳过重复下载。")
        else:
            gh.download_repo_archive(owner, repo, spec.branch, src_dir, log=log)
            write_local_repo_sha(src_dir, remote_sha)
            src_updated = True
    except Exception as exc:
        log(f"[汉化] 同步汉化仓库源码时出现异常（将继续检查匹配客户端版本的预制 Release）：{exc}")

    patch_updated = False
    status_msg = f"源码已更新 ({remote_sha[:7]})" if src_updated and remote_sha else "已是最新"
    client_ver = get_client_version(paths)
    if client_ver:
        existing_patch = find_local_localization_patch(src_dir, client_ver) if src_dir.is_dir() else None
        if not force and existing_patch and existing_patch.get("is_match"):
            log(f"[跳过] 客户端 v{client_ver} 预制汉化包已就绪（{existing_patch['path']}），无需重复下载。")
            if not src_updated:
                status_msg = f"已是最新（v{client_ver} 补丁已就绪）"
        else:
            patch_info = download_localization_patch_for_version(paths, gh, client_ver, log=log)
            if patch_info:
                patch_updated = True
                status_msg = f"已下载匹配补丁 v{patch_info['version']}（待修复部署）"
            else:
                status_msg = f"源码已更新（客户端 v{client_ver} 暂无预制汉化包）"
    else:
        log("[汉化] 未检测到本地 Antigravity 客户端，已仅同步汉化仓库源码。")

    if not remote_sha:
        remote_sha = read_local_repo_sha(src_dir, local_sha)

    builtin_meta["localization"] = {
        "sha": remote_sha,
        "last_remote": remote_sha[:7] if remote_sha else "",
        "update_available": False,
        "updated_at": utc_now_iso() if (src_updated or patch_updated) else (builtin_meta.get("localization", {}).get("updated_at") or utc_now_iso()),
    }
    save_registry(paths, reg)
    return {
        "id": "localization",
        "version": remote_sha[:7] or (f"v{client_ver}" if client_ver else "已更新"),
        "skipped": not (src_updated or patch_updated),
        "needs_restart": bool(src_updated or patch_updated),
        "status": status_msg,
    }


# ---- External JSON Catalog Feed Support ----

def import_feed_from_url(paths: AppPaths, gh: GitHubClient, url: str, log: LogFn) -> dict[str, Any]:
    """Fetch, validate, and store an external JSON plugin catalog from an HTTPS/GitHub URL."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise ValueError("请输入外部 JSON 清单链接。")
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("外部清单链接必须以 http:// 或 https:// 开头。")

    # Convert github.com/.../blob/... to raw.githubusercontent.com automatically
    fetch_url = clean_url
    if (parsed.hostname or "").lower() in ("github.com", "www.github.com"):
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) >= 5 and parts[2] == "blob":
            fetch_url = f"https://raw.githubusercontent.com/{parts[0]}/{parts[1]}/{parts[3]}/{'/'.join(parts[4:])}"

    log(f"[清单] 正在拉取外部 JSON 清单：{fetch_url}")
    resp = gh.session.get(fetch_url, timeout=25)
    if resp.status_code >= 400:
        raise RuntimeError(f"拉取外部清单失败：HTTP {resp.status_code}")
    try:
        raw_data = resp.json()
    except Exception as exc:
        raise ValueError(f"外部清单不是有效的 JSON：{exc}") from exc

    label = Path(parsed.path).stem or parsed.hostname or "external-feed"
    feed = normalize_feed_document(raw_data, source_label=label, source_type="url", source_ref=clean_url)
    upsert_feed(paths, feed)
    log(f"[清单] 已导入清单「{feed['name']}」，包含 {len(feed['plugins'])} 个推荐项。")
    return feed


def import_feed_from_file(paths: AppPaths, file_path: Path, log: LogFn) -> dict[str, Any]:
    """Load, validate, and store an external JSON plugin catalog from a local file."""
    if not file_path.is_file():
        raise FileNotFoundError(f"清单文件不存在：{file_path}")
    try:
        raw_data = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"本地清单不是有效的 JSON：{exc}") from exc
    feed = normalize_feed_document(raw_data, source_label=file_path.stem, source_type="local", source_ref=str(file_path.resolve()))
    upsert_feed(paths, feed)
    log(f"[清单] 已导入本地清单「{feed['name']}」，包含 {len(feed['plugins'])} 个推荐项。")
    return feed


def install_feed_entry(paths: AppPaths, gh: GitHubClient, entry: dict[str, Any], log: LogFn) -> list[dict[str, Any]]:
    """Install a single item from an imported JSON catalog feed."""
    repo_raw = str(entry.get("repo") or "").strip()
    ref = parse_github_url(repo_raw)
    repo_info = gh.get_repo_info(ref.owner, ref.repo)
    branch = str(entry.get("branch") or ref.branch or repo_info.get("default_branch") or "main")
    rel_path = str(entry.get("rel_path") or ref.subdir or ref.raw_file_path or "").strip("/")
    kind = str(entry.get("kind") or "auto").lower()

    if kind == "auto":
        # Auto-inspect and install primary matched candidates
        inspect_url = f"https://github.com/{ref.full_name}" + (f"/tree/{branch}/{rel_path}" if rel_path else "")
        inspected = inspect_github_repository(gh, inspect_url, log)
        chosen = [c for c in inspected["candidates"] if c.get("selected")] or inspected["candidates"][:1]
        return install_github_candidates(paths, gh, inspected["repo"], inspected["branch"], chosen, log)

    cand_name = str(entry.get("target_name") or entry.get("id") or ref.repo)
    cand = {
        "candidate_id": f"{kind}:{rel_path or '.'}",
        "kind": kind,
        "name": _sanitize_dir_name(cand_name),
        "display_name": str(entry.get("name") or cand_name),
        "rel_path": rel_path,
        "description": str(entry.get("description") or ""),
    }
    return install_github_candidates(paths, gh, ref.full_name, branch, [cand], log)


# ---- Universal GitHub Inspector & Installer ----

def inspect_github_repository(gh: GitHubClient, raw_url: str, log: LogFn) -> dict[str, Any]:
    """Download and analyze any GitHub repository or file URL to find installable plugins/skills/rules/scripts."""
    ref = parse_github_url(raw_url)
    log(f"[GitHub 检视] 正在获取 {ref.full_name} 的仓库元数据...")
    repo_info = gh.get_repo_info(ref.owner, ref.repo)
    default_branch = str(repo_info.get("default_branch") or "main")
    branch = ref.branch or default_branch
    commit_info = gh.get_branch_commit(ref.owner, ref.repo, branch)
    commit_sha = str(commit_info.get("sha") or "")

    # Direct single file URL
    if ref.raw_file_path:
        fname = Path(ref.raw_file_path).name
        ext = Path(fname).suffix.lower()
        kind = "rule" if ext == ".md" else "script"
        return {
            "repo": ref.full_name,
            "branch": branch,
            "commit_sha": commit_sha,
            "description": str(repo_info.get("description") or ""),
            "stars": int(repo_info.get("stargazers_count") or 0),
            "homepage": str(repo_info.get("html_url") or f"https://github.com/{ref.full_name}"),
            "raw_file_path": ref.raw_file_path,
            "candidates": [
                {
                    "candidate_id": f"file:{ref.raw_file_path}",
                    "kind": kind,
                    "name": _sanitize_dir_name(Path(fname).stem),
                    "display_name": fname,
                    "rel_path": ref.raw_file_path,
                    "description": f"单文件下载（{'规则文件' if kind == 'rule' else '独立脚本'}）",
                    "version": commit_sha[:7],
                    "selected": True,
                }
            ],
        }

    candidates: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="agy-inspect-") as tmp_str:
        tmp_dir = Path(tmp_str)
        zip_file = tmp_dir / f"{ref.repo}.zip"
        log(f"[GitHub 检视] 正在分析 {ref.full_name}@{branch} 仓库内容...")
        gh.download_repo_zip(ref.owner, ref.repo, branch, zip_file, log=log)
        root = safe_extract_zip(zip_file, tmp_dir / "extracted")
        scan_root = (root / ref.subdir).resolve() if ref.subdir else root
        if not scan_root.is_dir():
            raise FileNotFoundError(f"仓库中不存在子目录：{ref.subdir}")

        # 1. Native Antigravity plugins (plugin.json)
        plugin_dirs: list[Path] = []
        for pj in sorted(scan_root.rglob("plugin.json")):
            rel_parts = pj.relative_to(scan_root).parts
            if len(rel_parts) > 4 or any(p in ("node_modules", ".venv", ".git", "dist", "build") for p in rel_parts):
                continue
            pdir = pj.parent
            plugin_dirs.append(pdir)
            manifest = parse_plugin_manifest(pj)
            rel_dir = "" if pdir == root else pdir.relative_to(root).as_posix()
            default_name = manifest.get("name") or (ref.repo if pdir == root else pdir.name)
            candidates.append(
                {
                    "candidate_id": f"plugin:{rel_dir or '.'}",
                    "kind": "native_plugin",
                    "name": _sanitize_dir_name(str(default_name)),
                    "display_name": str(manifest.get("displayName") or default_name),
                    "rel_path": rel_dir,
                    "description": str(manifest.get("description") or repo_info.get("description") or "Antigravity 原生插件"),
                    "version": str(manifest.get("version") or commit_sha[:7]),
                    "selected": True,
                }
            )

        # 2. Standalone skills (SKILL.md outside detected plugins)
        for sk in sorted(scan_root.rglob("SKILL.md")):
            sdir = sk.parent
            if any(sdir == pd or is_subpath(sdir, pd) for pd in plugin_dirs):
                continue
            rel_parts = sk.relative_to(scan_root).parts
            if len(rel_parts) > 4 or any(p in ("node_modules", ".venv", ".git") for p in rel_parts):
                continue
            rel_dir = "" if sdir == root else sdir.relative_to(root).as_posix()
            skill_name = _sanitize_dir_name(ref.repo if sdir == root else sdir.name)
            candidates.append(
                {
                    "candidate_id": f"skill:{rel_dir or '.'}",
                    "kind": "skill",
                    "name": skill_name,
                    "display_name": f"Skill: {skill_name}",
                    "rel_path": rel_dir,
                    "description": f"独立技能包（将安装到 ~/.gemini/config/skills/{skill_name}）",
                    "version": commit_sha[:7],
                    "selected": len(plugin_dirs) == 0,
                }
            )

        # 3. Markdown rules (no 10-item truncation; support up to 6 levels & disambiguate colliding stems)
        md_rules = [
            f for f in sorted(scan_root.rglob("*.md"), key=lambda p: p.relative_to(scan_root).as_posix().lower())
            if len(f.relative_to(scan_root).parts) <= 6
            and f.name.lower() not in ("readme.md", "license.md", "changelog.md", "contributing.md")
            and not any(p in ("node_modules", ".venv", ".git", "dist", "build") for p in f.relative_to(scan_root).parts)
            and not any(is_subpath(f, pd) for pd in plugin_dirs)
        ]
        if not candidates:
            stem_counts: dict[str, int] = {}
            for rf in md_rules:
                key = _sanitize_dir_name(rf.stem).lower()
                stem_counts[key] = stem_counts.get(key, 0) + 1
            for rf in md_rules[:500]:
                rel_p = rf.relative_to(root).as_posix()
                base_stem = _sanitize_dir_name(rf.stem)
                if stem_counts.get(base_stem.lower(), 0) > 1 and rf.parent != root:
                    unique_name = _sanitize_dir_name(f"{rf.parent.name}-{rf.stem}")
                else:
                    unique_name = base_stem
                candidates.append(
                    {
                        "candidate_id": f"rule:{rel_p}",
                        "kind": "rule",
                        "name": unique_name,
                        "display_name": f"规则: {rf.name}",
                        "rel_path": rel_p,
                        "description": f"可导入规则管理器的 Markdown 文件 ({rel_p})",
                        "version": commit_sha[:7],
                        "selected": False,
                    }
                )

        # 4. Script repository download option
        script_files = [
            f.relative_to(scan_root).as_posix()
            for f in sorted(scan_root.rglob("*"))
            if f.is_file()
            and f.suffix.lower() in (".ps1", ".bat", ".cmd", ".py", ".js", ".sh")
            and len(f.relative_to(scan_root).parts) <= 4
            and not any(p in ("node_modules", ".venv", ".git") for p in f.relative_to(scan_root).parts)
        ]
        if script_files or not candidates:
            candidates.append(
                {
                    "candidate_id": f"script:{ref.subdir or '.'}",
                    "kind": "script_repo",
                    "name": _sanitize_dir_name(ref.repo),
                    "display_name": f"脚本仓库: {ref.repo}" if script_files else f"整仓下载: {ref.repo}",
                    "rel_path": ref.subdir,
                    "scripts_detected": script_files[:12],
                    "description": (
                        f"下载整仓到本地脚本目录并跟踪更新（检测到 {len(script_files)} 个脚本文件）"
                        if script_files
                        else "下载整仓到本地托管目录并跟踪 GitHub 更新"
                    ),
                    "version": commit_sha[:7],
                    "selected": len(candidates) == 0,
                }
            )

    log(f"[GitHub 检视] 完成：共发现 {len(candidates)} 个可安装项。")
    return {
        "repo": ref.full_name,
        "branch": branch,
        "commit_sha": commit_sha,
        "description": str(repo_info.get("description") or ""),
        "stars": int(repo_info.get("stargazers_count") or 0),
        "homepage": str(repo_info.get("html_url") or f"https://github.com/{ref.full_name}"),
        "raw_file_path": "",
        "candidates": candidates,
    }


def _sanitize_dir_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-.")
    return cleaned or "custom-plugin"


def install_github_candidates(
    paths: AppPaths,
    gh: GitHubClient,
    repo_full: str,
    branch: str,
    selected_candidates: list[dict[str, Any]],
    log: LogFn,
) -> list[dict[str, Any]]:
    """Download repo once and install all user-selected candidates, registering them for future updates."""
    if not selected_candidates:
        raise ValueError("请至少勾选一个要安装的项目。")
    owner, repo = repo_full.split("/", 1)
    commit_info = gh.get_branch_commit(owner, repo, branch)
    commit_sha = str(commit_info.get("sha") or "")
    installed_records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="agy-gh-inst-") as tmp_str:
        tmp_dir = Path(tmp_str)
        need_archive = any(not str(c.get("candidate_id", "")).startswith("file:") for c in selected_candidates)
        extracted_root: Optional[Path] = None
        if need_archive:
            zip_file = tmp_dir / f"{repo}.zip"
            log(f"[安装] 下载 {repo_full}@{branch}...")
            gh.download_repo_zip(owner, repo, branch, zip_file, log=log)
            extracted_root = safe_extract_zip(zip_file, tmp_dir / "extracted")

        for cand in selected_candidates:
            kind = cand["kind"]
            rel_path = (cand.get("rel_path") or "").strip("/")
            safe_name = _sanitize_dir_name(cand.get("name") or repo)
            display_name = cand.get("display_name") or safe_name

            if kind == "native_plugin":
                assert extracted_root is not None
                src = (extracted_root / rel_path).resolve() if rel_path else extracted_root
                if not (src / "plugin.json").is_file():
                    raise FileNotFoundError(f"选中目录缺少 plugin.json：{rel_path or '.'}")
                dest = assert_plain_path(paths.plugins_dir / safe_name)
                replace_directory_tree(src, dest, preserve_names=(".pet_root", ".venv"))
                item = {
                    "id": f"custom:plugin:{owner}/{repo}:{safe_name}",
                    "kind": "native_plugin",
                    "name": display_name,
                    "repo": repo_full,
                    "branch": branch,
                    "rel_path": rel_path,
                    "target_dir_name": safe_name,
                    "install_path": str(dest),
                    "description": cand.get("description") or "",
                    "installed_sha": commit_sha,
                    "last_remote_sha": commit_sha,
                    "update_available": False,
                    "updated_at": utc_now_iso(),
                }
                if cand.get("bound_manually"):
                    item["bound_manually"] = True
                upsert_custom_item(paths, item)
                installed_records.append(item)
                log(f"[安装完成] 原生插件 {display_name} -> {dest}")

            elif kind == "skill":
                assert extracted_root is not None
                src = (extracted_root / rel_path).resolve() if rel_path else extracted_root
                if not (src / "SKILL.md").is_file():
                    raise FileNotFoundError(f"选中目录缺少 SKILL.md：{rel_path or '.'}")
                dest = assert_plain_path(paths.skills_dir / safe_name)
                replace_directory_tree(src, dest, preserve_names=(".venv",))
                item = {
                    "id": f"custom:skill:{owner}/{repo}:{safe_name}",
                    "kind": "skill",
                    "name": display_name,
                    "repo": repo_full,
                    "branch": branch,
                    "rel_path": rel_path,
                    "target_dir_name": safe_name,
                    "install_path": str(dest),
                    "description": cand.get("description") or "",
                    "installed_sha": commit_sha,
                    "last_remote_sha": commit_sha,
                    "update_available": False,
                    "updated_at": utc_now_iso(),
                }
                upsert_custom_item(paths, item)
                installed_records.append(item)
                log(f"[安装完成] Skill {display_name} -> {dest}")

            elif kind == "rule":
                base_stem = _sanitize_dir_name(re.sub(r"(?:\.md)+$", "", safe_name, flags=re.IGNORECASE))
                preset_file = assert_plain_path(paths.rules_data_dir / "presets" / f"{base_stem}.md")
                if str(cand.get("candidate_id", "")).startswith("file:"):
                    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{rel_path}"
                    gh.download_file(raw_url, preset_file, log=log)
                else:
                    assert extracted_root is not None
                    src_file = (extracted_root / rel_path).resolve()
                    if not src_file.is_file():
                        raise FileNotFoundError(f"规则文件不存在：{rel_path}")
                    atomic_write_bytes(preset_file, src_file.read_bytes())
                item = {
                    "id": f"custom:rule:{owner}/{repo}:{base_stem}",
                    "kind": "rule",
                    "name": display_name,
                    "repo": repo_full,
                    "branch": branch,
                    "rel_path": rel_path,
                    "target_dir_name": preset_file.name,
                    "install_path": str(preset_file),
                    "description": cand.get("description") or "GitHub 规则预设",
                    "installed_sha": commit_sha,
                    "last_remote_sha": commit_sha,
                    "update_available": False,
                    "updated_at": utc_now_iso(),
                }
                upsert_custom_item(paths, item)
                installed_records.append(item)
                log(f"[导入完成] 规则预设 {display_name} -> {preset_file}")

            elif kind in ("script_repo", "script"):
                dest = assert_plain_path(paths.scripts_dir / safe_name)
                if str(cand.get("candidate_id", "")).startswith("file:"):
                    dest.mkdir(parents=True, exist_ok=True)
                    target_file = dest / Path(rel_path).name
                    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{rel_path}"
                    gh.download_file(raw_url, target_file, log=log)
                    scripts_list = [target_file.name]
                else:
                    assert extracted_root is not None
                    src = (extracted_root / rel_path).resolve() if rel_path else extracted_root
                    replace_directory_tree(src, dest, preserve_names=(".venv",))
                    scripts_list = [
                        f.relative_to(dest).as_posix()
                        for f in sorted(dest.rglob("*"))
                        if f.is_file() and f.suffix.lower() in (".ps1", ".bat", ".cmd", ".py", ".js", ".sh")
                    ][:20]
                item = {
                    "id": f"custom:script:{owner}/{repo}:{safe_name}",
                    "kind": "script_repo",
                    "name": display_name,
                    "repo": repo_full,
                    "branch": branch,
                    "rel_path": rel_path,
                    "target_dir_name": safe_name,
                    "install_path": str(dest),
                    "scripts_detected": scripts_list,
                    "description": cand.get("description") or "",
                    "installed_sha": commit_sha,
                    "last_remote_sha": commit_sha,
                    "update_available": False,
                    "updated_at": utc_now_iso(),
                }
                upsert_custom_item(paths, item)
                installed_records.append(item)
                log(f"[下载完成] 脚本仓库 {display_name} -> {dest}")
            else:
                raise ValueError(f"不支持的安装类型：{kind}")

    return installed_records


def _is_custom_install_intact(item: dict[str, Any]) -> bool:
    """Verify the installed artifact on disk still exists and has its expected entrypoint."""
    raw_path = item.get("install_path") or ""
    if not raw_path:
        return False
    p = Path(raw_path)
    kind = item.get("kind")
    if kind == "native_plugin":
        return p.is_dir() and (p / "plugin.json").is_file()
    if kind == "skill":
        return p.is_dir() and (p / "SKILL.md").is_file()
    if kind == "rule":
        return p.is_file()
    return p.exists()


def _custom_item_to_candidate(target: dict[str, Any]) -> dict[str, Any]:
    raw_name = target.get("target_dir_name") or target.get("name") or ""
    if target.get("kind") == "rule":
        raw_name = re.sub(r"(?:\.md)+$", "", str(raw_name), flags=re.IGNORECASE)
    cand: dict[str, Any] = {
        "candidate_id": f"{target['kind']}:{target.get('rel_path') or '.'}",
        "kind": target["kind"],
        "name": raw_name,
        "display_name": target["name"],
        "rel_path": target.get("rel_path") or "",
        "description": target.get("description") or "",
    }
    if target.get("bound_manually"):
        cand["bound_manually"] = True
    return cand


def update_custom_items_batch(
    paths: AppPaths,
    gh: GitHubClient,
    item_ids: list[str],
    *,
    force: bool = False,
    log: LogFn,
) -> list[dict[str, Any]]:
    """Update multiple custom items, skipping already-up-to-date items (unless force=True) and deduplicating repo downloads."""
    reg = load_registry(paths)
    by_id = {x.get("id"): x for x in reg.get("custom", [])}
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item_id in item_ids:
        target = by_id.get(item_id)
        if not target:
            log(f"[跳过] 未找到自定义插件记录：{item_id}")
            continue
        key = (target["repo"], target.get("branch") or "main")
        grouped.setdefault(key, []).append(target)

    results: list[dict[str, Any]] = []
    reg_dirty = False

    for (repo_full, branch), items in grouped.items():
        owner, repo = repo_full.split("/", 1)
        commit_info = gh.get_branch_commit(owner, repo, branch)
        remote_sha = str(commit_info.get("sha") or "")

        cands_to_install: list[dict[str, Any]] = []
        for item in items:
            local_sha = item.get("installed_sha") or ""
            intact = _is_custom_install_intact(item)
            if not force and remote_sha and local_sha == remote_sha and intact:
                log(f"[跳过] {item.get('name', item['id'])} 已是最新 ({local_sha[:7]})，无需重复下载。")
                if item.get("update_available") or item.get("last_remote_sha") != remote_sha:
                    item["last_remote_sha"] = remote_sha
                    item["update_available"] = False
                    reg_dirty = True
                results.append({"id": item["id"], "name": item.get("name", ""), "skipped": True, "status": "已是最新"})
            else:
                if not intact and local_sha == remote_sha:
                    log(f"[修复] 检测到 {item.get('name', item['id'])} 本地文件不完整，将重新下载恢复。")
                cands_to_install.append(_custom_item_to_candidate(item))

        if cands_to_install:
            installed = install_github_candidates(paths, gh, repo_full, branch, cands_to_install, log)
            results.extend(installed)

    if reg_dirty:
        # Refresh and persist only skipped flags without clobbering items updated by install_github_candidates
        fresh = load_registry(paths)
        skipped_ids = {r["id"] for r in results if r.get("skipped")}
        for c in fresh.get("custom", []):
            if c.get("id") in skipped_ids:
                c["update_available"] = False
        save_registry(paths, fresh)

    return results


def update_custom_item(
    paths: AppPaths,
    gh: GitHubClient,
    item_id: str,
    log: LogFn,
    *,
    force: bool = False,
) -> dict[str, Any]:
    res = update_custom_items_batch(paths, gh, [item_id], force=force, log=log)
    if not res:
        raise KeyError(f"未找到自定义插件记录：{item_id}")
    return res[0]


def bind_installed_plugin_to_github(
    paths: AppPaths,
    gh: GitHubClient,
    dir_name: str,
    repo_url: str,
    *,
    branch: str = "",
    rel_path: str = "",
    mark_current_as_latest: bool = True,
    log: LogFn,
) -> dict[str, Any]:
    """Manually bind an already-installed plugin directory under plugins_dir to a GitHub repo for tracking."""
    clean_dir = (dir_name or "").strip()
    if not clean_dir or "/" in clean_dir or "\\" in clean_dir or clean_dir in (".", ".."):
        raise ValueError("无效的插件目录名。")
    dest = assert_plain_path(paths.plugins_dir / clean_dir)
    if not is_subpath(dest, paths.plugins_dir) or not dest.is_dir():
        raise FileNotFoundError(f"未找到已安装的插件目录：{dest}")

    ref = parse_github_url(repo_url)
    log(f"[绑定] 正在验证 GitHub 仓库 {ref.full_name} ...")
    repo_info = gh.get_repo_info(ref.owner, ref.repo)
    resolved_branch = (branch or "").strip() or ref.branch or str(repo_info.get("default_branch") or "main")
    resolved_rel = (rel_path or "").strip().strip("/") or ref.subdir
    commit_info = gh.get_branch_commit(ref.owner, ref.repo, resolved_branch)
    remote_sha = str(commit_info.get("sha") or "")

    manifest = parse_plugin_manifest(dest / "plugin.json")
    display_name = str(manifest.get("displayName") or manifest.get("name") or clean_dir)
    description = str(manifest.get("description") or repo_info.get("description") or "")

    reg = load_registry(paths)
    # Remove any previous binding targeting the same plugin dir so bindings never duplicate
    reg["custom"] = [
        c for c in reg.get("custom", [])
        if not (c.get("kind") == "native_plugin" and c.get("target_dir_name") == clean_dir)
    ]
    item = {
        "id": f"custom:plugin:{ref.owner}/{ref.repo}:{clean_dir}",
        "kind": "native_plugin",
        "name": display_name,
        "repo": ref.full_name,
        "branch": resolved_branch,
        "rel_path": resolved_rel,
        "target_dir_name": clean_dir,
        "install_path": str(dest),
        "description": description,
        "installed_sha": remote_sha if mark_current_as_latest else "",
        "last_remote_sha": remote_sha,
        "update_available": not mark_current_as_latest,
        "bound_manually": True,
        "updated_at": utc_now_iso(),
    }
    reg["custom"].append(item)
    save_registry(paths, reg)
    log(
        f"[绑定完成] 插件 {display_name} ({clean_dir}) -> {ref.full_name}@{resolved_branch}"
        + (f"/{resolved_rel}" if resolved_rel else "")
        + f" (远端={remote_sha[:7]})"
    )
    return item


def unbind_installed_plugin(paths: AppPaths, dir_name: str, log: LogFn) -> bool:
    """Remove GitHub tracking binding for an installed plugin without touching its files."""
    clean_dir = (dir_name or "").strip()
    reg = load_registry(paths)
    before = len(reg.get("custom", []))
    reg["custom"] = [
        c for c in reg.get("custom", [])
        if not (c.get("kind") == "native_plugin" and c.get("target_dir_name") == clean_dir)
    ]
    changed = len(reg["custom"]) != before
    if changed:
        save_registry(paths, reg)
        log(f"[解绑] 已取消插件 {clean_dir} 的 GitHub 绑定（本地插件文件未改动）。")
    return changed


def uninstall_item(paths: AppPaths, item_id: str, log: LogFn) -> str:
    """Uninstall a custom registered item or direct plugin directory."""
    if item_id.startswith("plugindir:"):
        dir_name = item_id.split(":", 1)[1].strip()
        if not dir_name or "/" in dir_name or "\\" in dir_name or dir_name in (".", ".."):
            raise ValueError("无效的插件目录名。")
        dest = assert_plain_path(paths.plugins_dir / dir_name)
        if not is_subpath(dest, paths.plugins_dir):
            raise ValueError("插件路径越界。")
        if is_reparse_point(dest):
            raise ValueError(f"拒绝删除符号链接目录：{dest}")
        if dest.exists():
            safe_rmtree(dest)
            log(f"[卸载] 已删除插件目录：{dest}")
        reg = load_registry(paths)
        reg["custom"] = [
            c for c in reg.get("custom", [])
            if not (c.get("kind") == "native_plugin" and c.get("target_dir_name") == dir_name)
        ]
        save_registry(paths, reg)
        return f"已卸载插件 {dir_name}"

    reg = load_registry(paths)
    target = next((x for x in reg.get("custom", []) if x.get("id") == item_id), None)
    if not target:
        raise KeyError(f"未找到可卸载项目：{item_id}")
    install_path = Path(target["install_path"])
    allowed_roots = (paths.plugins_dir, paths.skills_dir, paths.scripts_dir, paths.rules_data_dir / "presets")
    if install_path.exists():
        if not any(is_subpath(install_path, r) for r in allowed_roots):
            raise ValueError(f"目标路径不在托管目录下，拒绝删除：{install_path}")
        if install_path.is_dir():
            safe_rmtree(install_path)
        else:
            assert_plain_path(install_path).unlink()
        log(f"[卸载] 已移除：{install_path}")
    remove_custom_item(paths, item_id)
    return f"已卸载 {target.get('name', item_id)}"
