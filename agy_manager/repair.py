"""Selective client repair, backup, proxy/localization deployment, and clean Antigravity restart."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import psutil

from .asar_utils import is_localized_asar, normalize_version, read_asar_package_version
from .catalog import find_custom_item_by_kind
from .github_client import GitHubClient
from .installer import (
    download_localization_patch_for_version,
    find_local_localization_patch,
    get_client_version,
    update_custom_item,
)
from .paths import (
    AppPaths,
    assert_plain_path,
    read_json,
    sha256_file,
)
from .proxy import detect_socks5_port, resolve_local_proxy_release, write_proxy_config_file

LogFn = Callable[[str], None]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def list_antigravity_pids() -> list[int]:
    pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name == "antigravity.exe":
                pids.append(int(proc.info["pid"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids


def stop_antigravity(log: LogFn, timeout: float = 10.0) -> None:
    pids = list_antigravity_pids()
    if not pids:
        log("[进程] Antigravity 当前未运行。")
        return
    log(f"[进程] 正在关闭 Antigravity 进程以释放文件锁（PID={pids}）...")
    procs: list[psutil.Process] = []
    for pid in pids:
        try:
            p = psutil.Process(pid)
            p.terminate()
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(procs, timeout=min(4.0, timeout))
    for p in alive:
        try:
            p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    psutil.wait_procs(alive, timeout=3.0)

    remaining = list_antigravity_pids()
    if remaining and os.name == "nt":
        for pid in remaining:
            subprocess.run(
                ["taskkill.exe", "/F", "/PID", str(pid), "/T"],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
            )
        time.sleep(1.5)
    if list_antigravity_pids():
        raise RuntimeError("Antigravity 进程仍在运行，已中止操作以免损坏打开中的文件。")
    log("[进程] Antigravity 进程已全部退出。")


def launch_antigravity(paths: AppPaths, log: LogFn, enable_cdp: bool = True) -> None:
    if not paths.antigravity_exe.is_file():
        raise FileNotFoundError(f"未找到客户端主程序：{paths.antigravity_exe}")
    env = os.environ.copy()
    env.pop("ELECTRON_RUN_AS_NODE", None)
    env.pop("NODE_OPTIONS", None)
    env["ANTIGRAVITY_INSTALL_DIR"] = str(paths.antigravity_dir)
    args = [str(paths.antigravity_exe)]
    if enable_cdp:
        args.extend(["--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1"])
        log("[进程] 正在启动 Antigravity（附带本机回环 CDP 调试参数）...")
    else:
        log("[进程] 正在启动 Antigravity...")
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(args, cwd=str(paths.antigravity_dir), env=env, creationflags=creationflags)


def _save_verified_backup(src: Path, backup_dir: Path, backup_name: str, log: LogFn) -> Optional[Path]:
    if not src.is_file():
        return None
    dst = assert_plain_path(backup_dir / backup_name)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    h1 = sha256_file(src)
    h2 = sha256_file(dst)
    if h1 != h2:
        raise RuntimeError(f"备份校验失败：{src}")
    log(f"[备份] {backup_name} (SHA256={h2[:12]}...)")
    return dst


def restore_clean_asar(paths: AppPaths, log: LogFn, enable_cdp: bool = True) -> str:
    """Restore original unlocalized app.asar from app.asar.bak."""
    if not paths.app_asar_bak.is_file():
        raise FileNotFoundError(f"未找到纯净备份：{paths.app_asar_bak}")
    if is_localized_asar(paths.app_asar_bak):
        raise RuntimeError("app.asar.bak 本身包含汉化标记，已停止还原以免误操作。")
    stop_antigravity(log)
    expected = sha256_file(paths.app_asar_bak)
    shutil.copy2(paths.app_asar_bak, assert_plain_path(paths.app_asar))
    if sha256_file(paths.app_asar) != expected:
        raise RuntimeError("还原 app.asar 后校验失败。")
    log("[汉化] 已从 app.asar.bak 还原纯净原版 app.asar。")
    launch_antigravity(paths, log, enable_cdp=enable_cdp)
    return "已还原纯净原版 app.asar 并重启 Antigravity。"


def run_repair_workflow(
    paths: AppPaths,
    *,
    components: list[str],  # subset of ["proxy", "localization"]
    update_first: bool = False,
    check_only: bool = False,
    enable_cdp: bool = True,
    manual_socks_port: int = 0,
    gh: Optional[GitHubClient] = None,
    log: LogFn,
) -> dict[str, Any]:
    """Run selective Proxy / Localization update-repair & restart workflow."""
    selected = set(components or []) & {"proxy", "localization"}
    if not selected:
        raise ValueError("请至少勾选代理补丁或中文汉化中的一项。")

    if not paths.antigravity_exe.is_file() or not paths.app_asar.is_file():
        raise FileNotFoundError(f"未检测到完整的 Antigravity 客户端目录：{paths.antigravity_dir}")

    proxy_item = find_custom_item_by_kind(paths, "proxy_patch")
    loc_item = find_custom_item_by_kind(paths, "localization_patch")

    if "proxy" in selected and not proxy_item:
        raise FileNotFoundError("尚未导入客户端代理补丁。请先在“插件与 GitHub 导入”中按需添加代理补丁仓库或从外部 JSON 清单安装。")
    if "localization" in selected and not loc_item:
        raise FileNotFoundError("尚未导入客户端汉化补丁。请先在“插件与 GitHub 导入”中按需添加汉化补丁仓库或从外部 JSON 清单安装。")

    if update_first and not check_only:
        if gh is None:
            raise RuntimeError("需要网络会话才能执行前置更新。")
        if "proxy" in selected and proxy_item:
            update_custom_item(paths, gh, proxy_item["id"], log=log)
            proxy_item = find_custom_item_by_kind(paths, "proxy_patch")
        if "localization" in selected and loc_item:
            update_custom_item(paths, gh, loc_item["id"], log=log)
            loc_item = find_custom_item_by_kind(paths, "localization_patch")

    client_ver = get_client_version(paths)
    log(f"[预检] 客户端目录：{paths.antigravity_dir}（版本 v{client_ver or '未知'}）")

    proxy_rel = None
    proxy_port = None
    if "proxy" in selected and proxy_item:
        proxy_base = Path(proxy_item.get("install_path") or paths.proxy_base_dir)
        proxy_rel = resolve_local_proxy_release(proxy_base)
        if not proxy_rel:
            raise FileNotFoundError(f"未找到本地代理包（{proxy_base}），请先在插件中心重装或勾选“修复前先更新”。")
        configured_port = manual_socks_port
        if not configured_port and paths.active_proxy_config.is_file():
            try:
                configured_port = int(read_json(paths.active_proxy_config, default={}).get("proxy", {}).get("port") or 0)
            except Exception:
                configured_port = 0
        proxy_port = detect_socks5_port(current_port=configured_port)
        if not proxy_port:
            if manual_socks_port:
                proxy_port = manual_socks_port
                log(f"[预检] 警告：手工端口 {manual_socks_port} 未通过连通测试，将按指定端口写入。")
            else:
                raise RuntimeError("未探测到可用的本地 SOCKS5 代理端口（已尝试系统代理及常用端口 20808/7890/7897/10808 等）。请先开启代理软件或在设置中指定端口。")
        log(f"[预检] 代理母本：{proxy_rel.version}（来源 {proxy_item['repo']}），已验证 SOCKS5 端口 127.0.0.1:{proxy_port}")

    cn_patch = None
    cn_skip_reason = ""
    if "localization" in selected and loc_item:
        cn_dir = Path(loc_item["install_path"])
        loc_repo = str(loc_item["repo"])
        loc_owner, loc_repo_name = loc_repo.split("/", 1)
        cn_patch = find_local_localization_patch(cn_dir, client_ver) if cn_dir.is_dir() else None
        if cn_patch and cn_patch.get("is_match"):
            log(f"[预检] 汉化补丁匹配客户端 v{client_ver}：{cn_patch['path']}")
        else:
            found_v = cn_patch["version"] if cn_patch else "无"
            if check_only:
                remote_ready = False
                if gh is not None and client_ver:
                    try:
                        rel = gh.get_release_by_tag(
                            loc_owner,
                            loc_repo_name,
                            f"v{client_ver}",
                        )
                        remote_ready = any(a.get("name") == "app.asar.ready" for a in (rel.get("assets") or []))
                    except Exception:
                        remote_ready = False
                if remote_ready:
                    log(
                        f"[预检] 本地汉化包为 v{found_v}，但 {loc_repo} 已发布匹配的 v{client_ver} 预制汉化包，执行修复时将自动拉取并部署。"
                    )
                else:
                    log(
                        f"[预检] 注意：客户端 v{client_ver} 暂无匹配的预制汉化包（本地={found_v}，远端暂未查到 v{client_ver}），部署时将自动跳过防白屏。"
                    )
            else:
                log(f"[预检] 本地汉化包（{found_v}）与客户端 v{client_ver or '未知'} 不匹配，尝试从 {loc_repo} 自动拉取 v{client_ver} 预制汉化包...")
                if gh is not None and client_ver:
                    try:
                        fetched = download_localization_patch_for_version(
                            paths,
                            gh,
                            client_ver,
                            repo_full=loc_repo,
                            src_dir=cn_dir,
                            log=log,
                        )
                        if fetched and fetched.get("is_match"):
                            cn_patch = fetched
                        else:
                            cn_skip_reason = f"{loc_repo} 暂未发布客户端 v{client_ver} 对应的预制汉化包"
                    except Exception as exc:
                        log(f"[汉化] 自动拉取 v{client_ver} 预制汉化包失败：{exc}")
                        cn_skip_reason = f"拉取 v{client_ver} 汉化包失败（{exc}）"
                else:
                    cn_skip_reason = f"本地暂无 v{client_ver or '未知'} 汉化包且未建立网络连接"

                if cn_patch and cn_patch.get("is_match"):
                    log(f"[预检] 已就绪匹配的汉化补丁 v{cn_patch['version']}：{cn_patch['path']}")
                else:
                    log(f"[预检] 注意：{cn_skip_reason or f'客户端 v{client_ver} 暂无匹配的预制汉化包'}，部署时将自动跳过防白屏。")

    if check_only:
        log("[预检] 全部预检通过！仅预检模式未关闭客户端、未修改任何文件。")
        return {"ok": True, "check_only": True, "client_version": client_ver, "proxy_port": proxy_port}

    # Guarantee user rules are never modified during repair
    rule_watch_paths: list[Path] = [paths.global_rule_target]
    state_dir = paths.rules_data_dir / "state"
    if state_dir.is_dir():
        for sf in state_dir.glob("*.json"):
            st = read_json(sf, default={})
            if isinstance(st, dict) and st.get("Target"):
                p = Path(st["Target"])
                if p not in rule_watch_paths:
                    rule_watch_paths.append(p)
    rule_hashes_before = {p: sha256_file(p) for p in rule_watch_paths}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = assert_plain_path(paths.backups_dir / f"repair-{stamp}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    log(f"[备份] 创建本次修复备份目录：{backup_dir}")
    _save_verified_backup(paths.app_asar, backup_dir, "app.asar.before", log)
    _save_verified_backup(paths.active_proxy_config, backup_dir, "app-config.json.before", log)
    _save_verified_backup(paths.app_asar_bak, backup_dir, "app.asar.bak.before", log)
    _save_verified_backup(paths.antigravity_dir / "version.dll", backup_dir, "version.dll.before", log)
    _save_verified_backup(paths.antigravity_dir / "dbghelp.dll", backup_dir, "dbghelp.dll.before", log)

    stop_antigravity(log)

    summary: dict[str, Any] = {
        "client_version": client_ver,
        "backup_dir": str(backup_dir),
        "applied": [],
        "skipped": [],
    }

    if "proxy" in selected and proxy_rel and proxy_port:
        write_proxy_config_file(paths.active_proxy_config, proxy_rel.mother_config, proxy_port)
        write_proxy_config_file(proxy_rel.mother_config, proxy_rel.mother_config, proxy_port)
        if os.name == "nt" and proxy_rel.doctor_path.is_file():
            log(f"[代理] 调用 doctor.ps1 部署代理 DLL ({proxy_rel.version})...")
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(proxy_rel.doctor_path),
                    "-Action",
                    "Repair",
                    "-InstallDir",
                    str(paths.antigravity_dir),
                    "-SourceDir",
                    str(proxy_rel.ide_dir),
                    "-ProxyHost",
                    "127.0.0.1",
                    "-ProxyPort",
                    str(proxy_port),
                    "-ProxyType",
                    "socks5",
                    "-OverwriteConfig",
                    "-Yes",
                    "-SkipExtension",
                ],
                capture_output=True,
                text=True,
                creationflags=CREATE_NO_WINDOW,
            )
            if proc.returncode != 0:
                log(f"[代理] doctor.ps1 返回 {proc.returncode}，回退为直接校验复制 version.dll...")
                shutil.copy2(proxy_rel.patch_dll, assert_plain_path(paths.antigravity_dir / "version.dll"))
        else:
            shutil.copy2(proxy_rel.patch_dll, assert_plain_path(paths.antigravity_dir / "version.dll"))

        if sha256_file(paths.antigravity_dir / "version.dll") != sha256_file(proxy_rel.patch_dll):
            raise RuntimeError("代理 version.dll 写后 SHA256 与母本不一致！")
        log(f"[代理] 部署并校验通过：{proxy_rel.version} (SOCKS5 127.0.0.1:{proxy_port})")
        summary["applied"].append(f"代理 ({proxy_rel.version}, 端口 {proxy_port})")

    cn_applied = False
    if "localization" in selected:
        if cn_patch and cn_patch.get("is_match"):
            patch_path = Path(cn_patch["path"])
            norm_client = normalize_version(client_ver)
            patch_ver = normalize_version(read_asar_package_version(patch_path))
            if not patch_path.is_file() or not norm_client or patch_ver != norm_client:
                raise RuntimeError(
                    f"汉化补丁版本校验未通过（客户端 v{norm_client or '?'}，补丁 v{patch_ver or '?'}），已中止覆盖防白屏。"
                )
            if not is_localized_asar(patch_path):
                raise RuntimeError(f"预制汉化包缺少汉化标记，已中止覆盖：{patch_path}")

            cur_localized = is_localized_asar(paths.app_asar)
            if not cur_localized:
                bak_exists = paths.app_asar_bak.is_file()
                bak_localized = bak_exists and is_localized_asar(paths.app_asar_bak)
                bak_ver = normalize_version(read_asar_package_version(paths.app_asar_bak)) if bak_exists else ""
                need_refresh_bak = (
                    not bak_exists
                    or bak_localized
                    or (bak_ver and bak_ver != norm_client)
                    or (sha256_file(paths.app_asar_bak) != sha256_file(paths.app_asar))
                )
                if need_refresh_bak:
                    if bak_exists and not bak_localized and bak_ver and bak_ver != norm_client:
                        archived = assert_plain_path(
                            paths.app_asar.parent / f"app.asar.bak.v{bak_ver}.{stamp}"
                        )
                        try:
                            shutil.copy2(paths.app_asar_bak, archived)
                        except OSError:
                            pass
                    expected_orig = sha256_file(paths.app_asar)
                    shutil.copy2(paths.app_asar, assert_plain_path(paths.app_asar_bak))
                    if sha256_file(paths.app_asar_bak) != expected_orig:
                        raise RuntimeError("保存纯净原版 app.asar.bak 后校验失败，已中止覆盖。")
                    log(f"[汉化] 已保存纯净原版备份（v{norm_client}）：{paths.app_asar_bak}")

            patch_sha = sha256_file(patch_path)
            target_asar = assert_plain_path(paths.app_asar)
            stage_asar = assert_plain_path(target_asar.parent / f".app.asar.stage-{os.getpid()}.tmp")
            try:
                log(f"[汉化] 正在校验并原子部署匹配补丁 v{patch_ver}（{patch_path.name}）...")
                shutil.copy2(patch_path, stage_asar)
                if sha256_file(stage_asar) != patch_sha:
                    raise RuntimeError("汉化包暂存写入 SHA256 校验不一致。")
                if normalize_version(read_asar_package_version(stage_asar)) != norm_client:
                    raise RuntimeError("暂存汉化包版本校验不一致，已阻止覆盖。")
                os.replace(stage_asar, target_asar)
            finally:
                if stage_asar.exists():
                    try:
                        stage_asar.unlink()
                    except OSError:
                        pass

            if not is_localized_asar(target_asar) or sha256_file(target_asar) != patch_sha:
                raise RuntimeError("部署汉化后校验失败：app.asar 未检测到汉化标记或哈希不一致！")
            cn_applied = True
            log(f"[汉化] 部署并校验通过（v{patch_ver}，SHA256={patch_sha[:12]}...）。")
            summary["applied"].append(f"中文汉化 (v{patch_ver})")
        else:
            reason = cn_skip_reason or f"客户端 v{client_ver} 暂无匹配的预制汉化包"
            log(f"[汉化] 已跳过：{reason}（防止白屏）。")
            summary["skipped"].append(f"中文汉化（{reason}）")

    launch_antigravity(paths, log, enable_cdp=enable_cdp)
    time.sleep(3.5)
    if not list_antigravity_pids():
        log("[警告] 客户端进程尚未检测到，请检查是否正在启动中。")

    for rp, old_hash in rule_hashes_before.items():
        if sha256_file(rp) != old_hash:
            raise RuntimeError(f"修复过程中检测到规则文件被意外修改：{rp}")

    log("[完成] 所选修复与部署步骤已全部完成并校验。")
    summary["ok"] = True
    summary["cn_applied"] = cn_applied
    return summary
