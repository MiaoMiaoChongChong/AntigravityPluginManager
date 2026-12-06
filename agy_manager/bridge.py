"""Thread-safe pywebview JS API bridge with background task execution and live log streaming."""

from __future__ import annotations

import os
import subprocess
import threading
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .asar_utils import is_localized_asar
from .catalog import (
    load_registry,
    remove_feed,
    resolve_effective_paths,
    save_settings,
    scan_installed_plugins,
)
from .github_client import GitHubClient, mask_github_token, sanitize_github_token
from .installer import (
    bind_installed_plugin_to_github,
    check_plugin_updates,
    enrich_custom_items_status,
    find_local_localization_patch,
    get_client_version,
    import_feed_from_file,
    import_feed_from_url,
    inspect_github_repository,
    install_feed_entry,
    install_github_candidates,
    unbind_installed_plugin,
    uninstall_item,
    update_custom_item,
    update_custom_items_batch,
)
from .paths import (
    find_git_exe,
    find_node_exe,
    find_python_for_pet,
    open_in_explorer,
)
from .proxy import build_http_session, detect_socks5_port, resolve_local_proxy_release
from .repair import (
    launch_antigravity,
    list_antigravity_pids,
    restore_clean_asar,
    run_repair_workflow,
)
from .rules import (
    delete_rule_preset,
    execute_rule_operation,
    get_rule_status,
    import_local_rule_file,
)
from .version import APP_NAME, APP_TITLE, APP_VERSION


class ManagerApi:
    """Exposed to JavaScript via window.pywebview.api."""

    def __init__(self) -> None:
        self._window = None
        self._lock = threading.Lock()
        self._task_lock = threading.Lock()
        self._logs: deque[dict[str, Any]] = deque(maxlen=1000)
        self._log_seq = 0
        self._task_running = False
        self._task_name = ""
        self._task_status = "idle"  # idle | running | done | error
        self._task_error = ""
        self._task_result: Any = None
        self._detected_socks_port: Optional[int] = None
        self._last_inspect_result: Optional[dict[str, Any]] = None

        paths, _ = resolve_effective_paths()
        paths.ensure_manager_dirs()
        self._log_file = paths.logs_dir / f"session-{datetime.now().strftime('%Y%m%d')}.log"
        self._append_log(f"{APP_TITLE} v{APP_VERSION} 已启动。")

    def attach_window(self, window: Any) -> None:
        self._window = window

    # ---- Logging & Background Task Engine ----

    def _append_log(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._log_seq += 1
            entry = {"seq": self._log_seq, "time": ts, "level": level, "message": str(message)}
            self._logs.append(entry)
        try:
            with self._log_file.open("a", encoding="utf-8") as f:
                f.write(f"[{ts}] [{level.upper()}] {message}\n")
        except OSError:
            pass

    def _start_task(self, name: str, fn: Callable[[], Any]) -> dict[str, Any]:
        with self._task_lock:
            if self._task_running:
                return {"ok": False, "error": f"当前正在执行任务：{self._task_name}，请等待完成后再试。"}
            self._task_running = True
            self._task_name = name
            self._task_status = "running"
            self._task_error = ""
            self._task_result = None

        self._append_log(f"▶ 开始任务：{name}", "info")

        def _worker() -> None:
            try:
                res = fn()
                with self._task_lock:
                    self._task_result = res
                    self._task_status = "done"
                self._append_log(f"✔ 任务完成：{name}", "success")
            except Exception as exc:
                err_msg = str(exc) or exc.__class__.__name__
                with self._task_lock:
                    self._task_error = err_msg
                    self._task_status = "error"
                self._append_log(f"✘ 任务失败：{err_msg}", "error")
                tb = traceback.format_exc().strip().splitlines()
                if tb:
                    self._append_log(f"  [详情] {tb[-1]}", "error")
            finally:
                with self._task_lock:
                    self._task_running = False

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return {"ok": True, "task_name": name}

    def get_task_state(self, since_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            new_logs = [e for e in self._logs if e["seq"] > int(since_seq or 0)]
            last_seq = self._log_seq
        with self._task_lock:
            return {
                "running": self._task_running,
                "name": self._task_name,
                "status": self._task_status,
                "error": self._task_error,
                "result": self._task_result,
                "logs": new_logs,
                "last_seq": last_seq,
            }

    def clear_logs(self) -> dict[str, Any]:
        with self._lock:
            self._logs.clear()
        return {"ok": True}

    def _make_github_client(self, token_override: Optional[str] = None) -> tuple[Any, dict[str, Any], GitHubClient]:
        paths, settings = resolve_effective_paths()
        if settings.get("proxy_mode") == "auto" and self._detected_socks_port is None:
            pref = int(settings.get("preferred_socks_port") or 0)
            self._detected_socks_port = detect_socks5_port(current_port=pref)
        session = build_http_session(
            proxy_mode=settings.get("proxy_mode", "auto"),
            custom_proxy=settings.get("custom_proxy", ""),
            detected_port=self._detected_socks_port,
        )
        raw_token = settings.get("github_token", "") if token_override is None else token_override
        gh = GitHubClient(session, token=raw_token)
        return paths, settings, gh

    # ---- Overview & Environment ----

    def get_overview(self, probe_proxy: bool = False) -> dict[str, Any]:
        paths, settings = resolve_effective_paths()
        if probe_proxy or (self._detected_socks_port is None and settings.get("proxy_mode") == "auto"):
            pref = int(settings.get("preferred_socks_port") or 0)
            self._detected_socks_port = detect_socks5_port(current_port=pref)

        client_exists = paths.antigravity_exe.is_file()
        client_ver = get_client_version(paths) if client_exists else ""
        pids = list_antigravity_pids()
        localized = is_localized_asar(paths.app_asar) if paths.app_asar.is_file() else False

        reg = load_registry(paths)
        custom_items = enrich_custom_items_status(paths, reg.get("custom", []), client_ver, localized)
        feeds = reg.get("feeds", [])
        installed_native = scan_installed_plugins(paths)

        proxy_item = next((x for x in custom_items if x.get("kind") == "proxy_patch"), None)
        loc_item = next((x for x in custom_items if x.get("kind") == "localization_patch"), None)

        proxy_rel = (
            resolve_local_proxy_release(Path(proxy_item["install_path"]))
            if proxy_item and proxy_item.get("install_path")
            else None
        )
        cn_dir = Path(loc_item["install_path"]) if loc_item and loc_item.get("install_path") else None
        cn_patch = find_local_localization_patch(cn_dir, client_ver) if (cn_dir and cn_dir.is_dir()) else None

        repair_components = {
            "proxy": {
                "installed": proxy_item is not None,
                "ready": proxy_rel is not None,
                "item_id": proxy_item["id"] if proxy_item else "",
                "name": proxy_item["name"] if proxy_item else "客户端代理补丁（version.dll + config.json）",
                "repo": proxy_item["repo"] if proxy_item else "",
                "version": proxy_rel.version if proxy_rel else "",
                "deployed": bool(proxy_item.get("deployed")) if proxy_item else False,
                "detail": proxy_item.get("status_detail", "") if proxy_item else "未导入（可在“插件与 GitHub 导入”按需添加）",
            },
            "localization": {
                "installed": loc_item is not None,
                "ready": bool(cn_patch and cn_patch.get("is_match")),
                "item_id": loc_item["id"] if loc_item else "",
                "name": loc_item["name"] if loc_item else "客户端汉化补丁（app.asar）",
                "repo": loc_item["repo"] if loc_item else "",
                "branch": loc_item.get("branch", "") if loc_item else "",
                "version": cn_patch["version"] if cn_patch else "",
                "deployed": localized,
                "detail": loc_item.get("status_detail", "") if loc_item else "未导入（可在“插件与 GitHub 导入”按需添加）",
            },
        }

        updates_count = sum(1 for x in custom_items if x.get("update_available"))

        backups: list[dict[str, Any]] = []
        if paths.backups_dir.is_dir():
            for b in sorted(paths.backups_dir.iterdir(), key=lambda p: p.name, reverse=True)[:15]:
                if b.is_dir():
                    backups.append({"name": b.name, "path": str(b)})

        return {
            "app": {"name": APP_NAME, "title": APP_TITLE, "version": APP_VERSION},
            "client": {
                "installed": client_exists,
                "dir": str(paths.antigravity_dir),
                "version": client_ver,
                "running": len(pids) > 0,
                "pids": pids,
                "localized": localized,
                "has_clean_backup": paths.app_asar_bak.is_file(),
                "cn_patch": cn_patch,
                "proxy_version": proxy_rel.version if proxy_rel else "",
            },
            "proxy": {
                "mode": settings.get("proxy_mode", "auto"),
                "custom_proxy": settings.get("custom_proxy", ""),
                "detected_socks_port": self._detected_socks_port,
            },
            "tools": {
                "node": str(find_node_exe() or ""),
                "python": str(find_python_for_pet() or ""),
                "git": str(find_git_exe() or ""),
            },
            "paths": {
                "antigravity_dir": str(paths.antigravity_dir),
                "plugins_dir": str(paths.plugins_dir),
                "skills_dir": str(paths.skills_dir),
                "scratch_dir": str(paths.scratch_dir),
                "scripts_dir": str(paths.scripts_dir),
                "backups_dir": str(paths.backups_dir),
                "logs_dir": str(paths.logs_dir),
            },
            "settings": settings,
            "custom_items": custom_items,
            "repair_components": repair_components,
            "feeds": feeds,
            "installed_plugins": installed_native,
            "updates_count": updates_count,
            "backups": backups,
        }

    def probe_proxy(self) -> dict[str, Any]:
        paths, settings = resolve_effective_paths()
        pref = int(settings.get("preferred_socks_port") or 0)
        port = detect_socks5_port(current_port=pref)
        self._detected_socks_port = port
        if port:
            self._append_log(f"[代理探测] 成功连通本地 SOCKS5 代理：127.0.0.1:{port}", "success")
        else:
            self._append_log("[代理探测] 未发现可连通 Google OAuth 的本地 SOCKS5 代理端口。", "warn")
        return {"port": port}

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        paths, _ = resolve_effective_paths()
        clean_updates = dict(updates or {})
        if "github_token" in clean_updates:
            clean_updates["github_token"] = sanitize_github_token(str(clean_updates.get("github_token") or ""))
        saved = save_settings(paths, clean_updates)
        self._detected_socks_port = None
        if "github_token" in clean_updates:
            masked = mask_github_token(saved.get("github_token", ""))
            if masked:
                self._append_log(f"[设置] 配置已保存（已启用 GitHub Token：{masked}）。", "success")
            else:
                self._append_log("[设置] 配置已保存（GitHub Token 为空，使用公开免配额与匿名模式）。", "success")
        else:
            self._append_log("[设置] 配置已保存。", "success")
        return {"ok": True, "settings": saved}

    def test_github_token(self, token_override: Optional[str] = None) -> dict[str, Any]:
        """Validate GitHub connectivity and current/entered Token quota."""
        try:
            _, _, gh = self._make_github_client(token_override=token_override)
            res = gh.check_rate_limit()
            if res.get("ok"):
                if res.get("authenticated"):
                    who = f"账号 {res['login']}，" if res.get("login") else ""
                    self._append_log(
                        f"[GitHub] Token 验证通过（{who}REST API 配额 {res['remaining']}/{res['limit']}，重置于 {res['reset_at'] or '未知'}）。",
                        "success",
                    )
                else:
                    self._append_log(
                        f"[GitHub] 当前为匿名模式（REST API 配额 {res['remaining']}/{res['limit']}，分支更新检查已自动走免配额通道）。",
                        "info",
                    )
            else:
                self._append_log(f"[GitHub] Token 验证失败：{res.get('error')}", "error")
            return res
        except Exception as exc:
            msg = f"连接 GitHub 失败：{exc}"
            self._append_log(f"[GitHub] {msg}", "error")
            return {"ok": False, "error": msg}

    # ---- Plugin Center, External JSON Feeds & GitHub Importer ----

    def check_updates(self, ids: Optional[list[str]] = None) -> dict[str, Any]:
        def _run():
            paths, _, gh = self._make_github_client()
            return check_plugin_updates(paths, gh, ids, self._append_log)

        return self._start_task("检查 GitHub 插件更新", _run)

    def install_selected_plugins(self, ids: list[str], force: bool = False) -> dict[str, Any]:
        chosen = list(ids or [])
        if not chosen:
            return {"ok": False, "error": "请先勾选至少一个插件。"}

        def _run():
            paths, _, gh = self._make_github_client()
            reg = load_registry(paths)
            custom_ids = {c.get("id") for c in reg.get("custom", [])}
            custom_batch: list[str] = []
            for item_id in chosen:
                if item_id in custom_ids:
                    custom_batch.append(item_id)
                else:
                    self._append_log(f"[跳过] 未知组件 ID：{item_id}", "warn")
            if custom_batch:
                return update_custom_items_batch(paths, gh, custom_batch, force=bool(force), log=self._append_log)
            return []

        action_label = "重装" if force else "安装/更新"
        return self._start_task(f"{action_label} {len(chosen)} 个组件", _run)

    def import_feed_url(self, url: str) -> dict[str, Any]:
        raw = (url or "").strip()
        if not raw:
            return {"ok": False, "error": "请输入外部 JSON 清单链接。"}

        def _run():
            paths, _, gh = self._make_github_client()
            return import_feed_from_url(paths, gh, raw, self._append_log)

        return self._start_task("导入外部 JSON 插件清单", _run)

    def import_feed_local(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False, "error": "窗口未就绪。"}
        import webview

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=("JSON 插件清单 (*.json)", "All files (*.*)"),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        src = Path(result[0])
        try:
            paths, _ = resolve_effective_paths()
            feed = import_feed_from_file(paths, src, self._append_log)
            return {"ok": True, "data": feed}
        except Exception as exc:
            self._append_log(f"[清单] 导入失败：{exc}", "error")
            return {"ok": False, "error": str(exc)}

    def refresh_feed(self, feed_id: str) -> dict[str, Any]:
        def _run():
            paths, _, gh = self._make_github_client()
            reg = load_registry(paths)
            feed = next((f for f in reg.get("feeds", []) if f.get("id") == feed_id), None)
            if not feed:
                raise KeyError(f"未找到外部清单：{feed_id}")
            if feed.get("source_type") == "url":
                return import_feed_from_url(paths, gh, feed["source_ref"], self._append_log)
            return import_feed_from_file(paths, Path(feed["source_ref"]), self._append_log)

        return self._start_task(f"刷新外部清单：{feed_id}", _run)

    def delete_feed(self, feed_id: str) -> dict[str, Any]:
        paths, _ = resolve_effective_paths()
        ok = remove_feed(paths, feed_id)
        if ok:
            self._append_log(f"[清单] 已移除外部清单：{feed_id}", "info")
        return {"ok": ok}

    def install_from_feed(self, feed_id: str, entry_id: str) -> dict[str, Any]:
        paths, _ = resolve_effective_paths()
        reg = load_registry(paths)
        feed = next((f for f in reg.get("feeds", []) if f.get("id") == feed_id), None)
        if not feed:
            return {"ok": False, "error": "未找到对应的外部清单。"}
        entry = next((e for e in feed.get("plugins", []) if e.get("id") == entry_id), None)
        if not entry:
            return {"ok": False, "error": "未找到对应的推荐插件项。"}

        def _run():
            eff_paths, _, gh = self._make_github_client()
            return install_feed_entry(eff_paths, gh, entry, self._append_log)

        return self._start_task(f"从清单安装：{entry.get('name', entry_id)}", _run)

    def inspect_github(self, url: str) -> dict[str, Any]:
        raw = (url or "").strip()
        if not raw:
            return {"ok": False, "error": "请输入 GitHub 仓库地址或 owner/repo。"}

        def _run():
            _, _, gh = self._make_github_client()
            info = inspect_github_repository(gh, raw, self._append_log)
            self._last_inspect_result = info
            return info

        return self._start_task(f"解析 GitHub 仓库：{raw}", _run)

    def install_from_github_selection(self, repo: str, branch: str, selected_candidates: list[dict[str, Any]]) -> dict[str, Any]:
        def _run():
            paths, _, gh = self._make_github_client()
            return install_github_candidates(paths, gh, repo, branch, selected_candidates, self._append_log)

        return self._start_task(f"从 GitHub 安装：{repo}", _run)

    def uninstall_plugin(self, item_id: str) -> dict[str, Any]:
        def _run():
            paths, _ = resolve_effective_paths()
            msg = uninstall_item(paths, item_id, self._append_log)
            return {"message": msg}

        return self._start_task(f"卸载组件：{item_id}", _run)

    def bind_installed_plugin(
        self,
        dir_name: str,
        repo_url: str,
        branch: str = "",
        rel_path: str = "",
        mark_current_as_latest: bool = True,
    ) -> dict[str, Any]:
        if not (repo_url or "").strip():
            return {"ok": False, "error": "请输入 GitHub 仓库地址或 owner/repo。"}

        def _run():
            paths, _, gh = self._make_github_client()
            return bind_installed_plugin_to_github(
                paths,
                gh,
                dir_name,
                repo_url,
                branch=branch,
                rel_path=rel_path,
                mark_current_as_latest=bool(mark_current_as_latest),
                log=self._append_log,
            )

        return self._start_task(f"绑定 GitHub 仓库：{dir_name}", _run)

    def unbind_plugin(self, dir_name: str) -> dict[str, Any]:
        try:
            paths, _ = resolve_effective_paths()
            ok = unbind_installed_plugin(paths, dir_name, self._append_log)
            return {"ok": ok}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_downloaded_script(self, script_dir: str, rel_script: str) -> dict[str, Any]:
        base = Path(script_dir).resolve()
        target = (base / rel_script).resolve()
        if not target.is_file():
            return {"ok": False, "error": f"脚本不存在：{target}"}
        ext = target.suffix.lower()
        try:
            if os.name == "nt":
                if ext == ".ps1":
                    subprocess.Popen(
                        ["cmd.exe", "/c", "start", "PowerShell Script", "powershell.exe", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(target)],
                        cwd=str(target.parent),
                    )
                elif ext in (".bat", ".cmd"):
                    subprocess.Popen(
                        ["cmd.exe", "/c", "start", "Batch Script", "cmd.exe", "/k", str(target)],
                        cwd=str(target.parent),
                    )
                elif ext == ".py":
                    py = find_python_for_pet()
                    if not py:
                        return {"ok": False, "error": "未找到本机 Python 解释器。"}
                    subprocess.Popen(
                        ["cmd.exe", "/c", "start", "Python Script", "cmd.exe", "/k", str(py), str(target)],
                        cwd=str(target.parent),
                    )
                elif ext == ".js":
                    node = find_node_exe()
                    if not node:
                        return {"ok": False, "error": "未找到本机 Node.js 解释器。"}
                    subprocess.Popen(
                        ["cmd.exe", "/c", "start", "Node Script", "cmd.exe", "/k", str(node), str(target)],
                        cwd=str(target.parent),
                    )
                else:
                    open_in_explorer(target)
                self._append_log(f"[脚本] 已在新终端窗口启动：{target}", "info")
                return {"ok": True}
            open_in_explorer(target)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---- Rules Manager ----

    def get_rules(self, scope: str = "Global", project_path: str = "") -> dict[str, Any]:
        try:
            paths, _ = resolve_effective_paths()
            return {"ok": True, "data": get_rule_status(paths, scope, project_path)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def apply_rule_action(
        self,
        operation: str,
        scope: str = "Global",
        project_path: str = "",
        preset_id: str = "",
        replace_existing: bool = False,
        original: bool = False,
    ) -> dict[str, Any]:
        def _run():
            paths, _ = resolve_effective_paths()
            return execute_rule_operation(
                paths,
                operation=operation,
                scope=scope,
                project_path=project_path,
                preset_id=preset_id,
                replace_existing=bool(replace_existing),
                original=bool(original),
                log=self._append_log,
            )

        label = {"Install": f"应用规则 {preset_id}", "Default": "恢复默认规则", "Restore": "回滚规则备份"}.get(operation, operation)
        return self._start_task(f"{label} ({scope})", _run)

    def remove_rule_preset(self, preset_id: str) -> dict[str, Any]:
        try:
            paths, _ = resolve_effective_paths()
            msg = delete_rule_preset(paths, preset_id)
            self._append_log(f"[规则] {msg}", "info")
            return {"ok": True, "message": msg}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def import_local_rule(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False, "error": "窗口未就绪。"}
        import webview

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=("Markdown 规则 (*.md)", "All files (*.*)"),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        src = Path(result[0])
        paths, _ = resolve_effective_paths()
        info = import_local_rule_file(paths, src)
        self._append_log(f"[规则] 已导入本地规则预设：{src.name}", "success")
        return {"ok": True, "data": info}

    # ---- Repair & Restart ----

    def run_repair(
        self,
        components: list[str],
        update_first: bool = False,
        check_only: bool = False,
        enable_cdp: bool = True,
    ) -> dict[str, Any]:
        def _run():
            paths, settings, gh = self._make_github_client()
            pref_port = int(settings.get("preferred_socks_port") or 0)
            return run_repair_workflow(
                paths,
                components=components,
                update_first=bool(update_first),
                check_only=bool(check_only),
                enable_cdp=bool(enable_cdp),
                manual_socks_port=pref_port,
                gh=gh,
                log=self._append_log,
            )

        title = "客户端修复预检" if check_only else ("更新并修复重启 Antigravity" if update_first else "修复并重启 Antigravity")
        return self._start_task(title, _run)

    def restore_original_asar(self) -> dict[str, Any]:
        def _run():
            paths, settings = resolve_effective_paths()
            msg = restore_clean_asar(paths, self._append_log, enable_cdp=bool(settings.get("enable_cdp_args", True)))
            return {"message": msg}

        return self._start_task("还原纯净原版 app.asar", _run)

    def quick_launch_antigravity(self) -> dict[str, Any]:
        try:
            paths, settings = resolve_effective_paths()
            launch_antigravity(paths, self._append_log, enable_cdp=bool(settings.get("enable_cdp_args", True)))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---- Native OS Helpers ----

    def pick_folder(self, title: str = "选择文件夹") -> dict[str, Any]:
        if not self._window:
            return {"ok": False, "error": "窗口未就绪。"}
        import webview

        res = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        if not res:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": str(res[0])}

    def open_path(self, path_str: str) -> dict[str, Any]:
        try:
            open_in_explorer(Path(path_str))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
