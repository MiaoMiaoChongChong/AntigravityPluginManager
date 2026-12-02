"""Transactional Antigravity rules manager (Global & Project GEMINI.md) with backup & rollback."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .catalog import load_registry, save_registry
from .paths import (
    AppPaths,
    assert_plain_path,
    atomic_write_bytes,
    is_subpath,
    read_json,
    sha256_bytes,
    sha256_file,
    write_json,
)

LogFn = Callable[[str], None]

GLOBAL_LEGACY_CANDIDATES = [".gemini/config/GEMINI.md", ".gemini/rules/GEMINI.md"]
GLOBAL_OTHER_CANDIDATES = [".gemini/AGENTS.md", ".gemini/config/AGENTS.md"]


@dataclass
class RuleContext:
    scope: str  # Global | Project
    root: Path
    target: Path
    paths: list[Path]
    key: str
    state_path: Path


def _presets_dir(paths: AppPaths) -> Path:
    d = paths.rules_data_dir / "presets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_rule_presets(paths: AppPaths) -> list[dict[str, Any]]:
    """List all user-imported Markdown rule presets stored locally."""
    pdir = _presets_dir(paths)
    items: list[dict[str, Any]] = []

    reg = load_registry(paths)
    custom_rules_by_file = {
        c.get("target_dir_name", "").lower(): c
        for c in reg.get("custom", [])
        if c.get("kind") == "rule"
    }
    for md in sorted(pdir.glob("*.md"), key=lambda p: p.name.lower()):
        meta = custom_rules_by_file.get(md.name.lower(), {})
        actual = sha256_file(md) or ""
        items.append(
            {
                "id": f"rule:{md.stem}",
                "name": meta.get("name") or md.stem,
                "filename": md.name,
                "path": str(md),
                "sha256": actual,
                "source": meta.get("repo") or "本地导入",
                "custom_item_id": meta.get("id") or "",
            }
        )
    return items


def import_local_rule_file(paths: AppPaths, source_file: Path, preset_name: str = "") -> dict[str, Any]:
    if not source_file.is_file():
        raise FileNotFoundError(f"文件不存在：{source_file}")
    stem = (preset_name.strip() or source_file.stem).replace("/", "-").replace("\\", "-")
    dest = assert_plain_path(_presets_dir(paths) / f"{stem}.md")
    data = source_file.read_bytes()
    atomic_write_bytes(dest, data)
    return {"id": f"rule:{stem}", "path": str(dest), "sha256": sha256_bytes(data)}


def delete_rule_preset(paths: AppPaths, preset_id: str) -> str:
    presets = list_rule_presets(paths)
    chosen = next((p for p in presets if p["id"] == preset_id), None)
    if not chosen:
        raise FileNotFoundError(f"未找到规则预设：{preset_id}")
    target = assert_plain_path(Path(chosen["path"]))
    if not is_subpath(target, _presets_dir(paths)):
        raise ValueError("规则文件路径越界。")
    if target.is_file():
        target.unlink()
    if chosen.get("custom_item_id"):
        reg = load_registry(paths)
        reg["custom"] = [c for c in reg.get("custom", []) if c.get("id") != chosen["custom_item_id"]]
        save_registry(paths, reg)
    return f"已移除规则预设：{chosen['name']}"


def _preset_hashes(paths: AppPaths) -> dict[str, str]:
    return {p["sha256"]: p["name"] for p in list_rule_presets(paths) if p.get("sha256")}


def classify_rule_hash(paths: AppPaths, file_hash: Optional[str]) -> str:
    if not file_hash:
        return "Absent"
    known = _preset_hashes(paths)
    if file_hash in known:
        return known[file_hash]
    return "Custom"


def get_rule_context(paths: AppPaths, scope: str, project_path: str = "") -> RuleContext:
    norm_scope = "Global" if scope == "Global" else "Project"
    if norm_scope == "Global":
        root = paths.profile_root
        target = (root / ".gemini" / "GEMINI.md").resolve()
        legacy_rels = GLOBAL_LEGACY_CANDIDATES
    else:
        if not project_path or not project_path.strip():
            raise ValueError("项目作用域必须提供完整项目目录路径。")
        p = Path(project_path.strip().strip('"'))
        if not p.is_absolute():
            raise ValueError("项目目录必须是完整绝对路径。")
        root = p.resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"项目目录不存在：{root}")
        drive_root = Path(root.anchor).resolve()
        gemini_dir = (paths.profile_root / ".gemini").resolve()
        protected = {
            os.path.normcase(str(drive_root)),
            os.path.normcase(str(paths.profile_root)),
            os.path.normcase(str(gemini_dir)),
            os.path.normcase(str(paths.manager_data_dir)),
        }
        if (
            os.path.normcase(str(root)) in protected
            or is_subpath(root, gemini_dir)
            or is_subpath(root, paths.manager_data_dir)
        ):
            raise ValueError(f"该目录受保护，不能作为项目根目录：{root}")
        target = (root / "GEMINI.md").resolve()
        legacy_rels = []

    all_paths: list[Path] = [target]
    for rel in legacy_rels:
        cand = (root / rel).resolve()
        if not is_subpath(cand, root):
            raise ValueError(f"规则路径越界：{cand}")
        if cand not in all_paths:
            all_paths.append(cand)
    if not is_subpath(target, root):
        raise ValueError(f"主规则路径越界：{target}")

    key = sha256_bytes(f"{norm_scope}|{str(target).lower()}".encode("utf-8"))
    state_path = paths.rules_data_dir / "state" / f"{key}.json"
    return RuleContext(scope=norm_scope, root=root, target=target, paths=all_paths, key=key, state_path=state_path)


def collect_ambient_warnings(paths: AppPaths, ctx: RuleContext) -> list[str]:
    warnings: list[str] = []
    for rel in GLOBAL_OTHER_CANDIDATES:
        other = (paths.profile_root / rel).resolve()
        if other.is_file():
            warnings.append(f"其他全局规则仍会参与加载：{other}")
    if ctx.scope == "Global":
        for p in ctx.paths:
            if p != ctx.target and classify_rule_hash(paths, sha256_file(p)) == "Custom":
                warnings.append(f"保留其他位置的个人规则，可能叠加：{p}")
    else:
        global_ctx = get_rule_context(paths, "Global")
        for p in global_ctx.paths:
            if p.is_file():
                warnings.append(f"全局规则仍存在，可能与项目规则叠加：{p}")
        ancestor = ctx.root.parent
        while ancestor != ancestor.parent:
            for name in ("GEMINI.md", "AGENTS.md"):
                cand = ancestor / name
                if cand.is_file():
                    warnings.append(f"上级目录存在规则：{cand}")
            ancestor = ancestor.parent
        for rel in ("AGENTS.md", ".agents/rules", ".gemini/rules"):
            cand = ctx.root / rel
            if cand.exists():
                warnings.append(f"项目存在其他规则入口（本工具不清空）：{cand}")
    return warnings


def get_rule_status(paths: AppPaths, scope: str = "Global", project_path: str = "") -> dict[str, Any]:
    ctx = get_rule_context(paths, scope, project_path)
    state = read_json(ctx.state_path, default=None)
    entries = []
    for p in ctx.paths:
        h = sha256_file(p)
        entries.append(
            {
                "path": str(p),
                "is_primary": p == ctx.target,
                "kind": classify_rule_hash(paths, h),
                "sha256": h or "",
                "exists": h is not None,
            }
        )
    return {
        "scope": ctx.scope,
        "root": str(ctx.root),
        "target": str(ctx.target),
        "active_kind": entries[0]["kind"] if entries else "Absent",
        "entries": entries,
        "state": state,
        "warnings": collect_ambient_warnings(paths, ctx),
        "presets": list_rule_presets(paths),
    }


def _read_backup_manifest(paths: AppPaths, ctx: RuleContext, backup_id: str) -> tuple[Path, dict[str, Any]]:
    bdir = assert_plain_path(paths.rules_data_dir / "backups" / backup_id)
    manifest = read_json(bdir / "manifest.json", default=None)
    if not isinstance(manifest, dict):
        raise FileNotFoundError(f"备份清单不存在或已损坏：{backup_id}")
    if manifest.get("Target") != str(ctx.target) or manifest.get("Scope") != ctx.scope:
        raise ValueError("该备份不属于当前作用域目标。")
    allowed = {os.path.normcase(str(p)) for p in ctx.paths}
    for before in manifest.get("Before", []):
        if os.path.normcase(before["Path"]) not in allowed:
            raise ValueError("备份清单包含越界路径。")
        if before.get("Existed"):
            payload = assert_plain_path(bdir / before["Payload"])
            if sha256_file(payload) != before.get("Sha256"):
                raise RuntimeError(f"备份文件校验失败：{payload}")
    return bdir, manifest


def execute_rule_operation(
    paths: AppPaths,
    *,
    operation: str,  # Install | Default | Restore
    scope: str = "Global",
    project_path: str = "",
    preset_id: str = "",
    replace_existing: bool = False,
    original: bool = False,
    log: Optional[LogFn] = None,
) -> dict[str, Any]:
    """Transactionally apply a rule preset, restore default, or rollback to backup."""
    _log = log or (lambda _m: None)
    paths.ensure_manager_dirs()
    ctx = get_rule_context(paths, scope, project_path)
    state = read_json(ctx.state_path, default=None)
    known_hashes = _preset_hashes(paths)

    changes: list[dict[str, Any]] = []
    restoring_id = ""

    if operation == "Install":
        presets = list_rule_presets(paths)
        chosen = next((p for p in presets if p["id"] == preset_id), None)
        if not chosen:
            raise ValueError(f"未找到规则预设：{preset_id}")
        pfile = Path(chosen["path"])
        if not pfile.is_file():
            raise FileNotFoundError(f"规则预设文件不存在：{pfile}")
        preset_bytes = pfile.read_bytes()
        preset_hash = sha256_bytes(preset_bytes)

        current_hash = sha256_file(ctx.target)
        current_kind = classify_rule_hash(paths, current_hash)
        if current_kind == "Custom" and not replace_existing:
            raise RuntimeError(f"检测到已有个人自定义规则（{ctx.target}），已保留。如确认整份替换，请勾选“允许整份覆盖已有个人自定义规则”（替换前仍会自动备份）。")
        if current_hash != preset_hash:
            changes.append({"path": ctx.target, "bytes": preset_bytes, "before": current_hash, "after": preset_hash})

        for other in ctx.paths:
            if other == ctx.target:
                continue
            oh = sha256_file(other)
            if oh and oh in known_hashes:
                changes.append({"path": other, "bytes": None, "before": oh, "after": None})

    elif operation == "Default":
        for p in ctx.paths:
            ch = sha256_file(p)
            ck = classify_rule_hash(paths, ch)
            if ck not in ("Absent", "Custom"):
                restore_bytes = None
                if state and (state.get("PersonalBackup") or state.get("FirstBackup")):
                    bid = state.get("PersonalBackup") or state.get("FirstBackup")
                    try:
                        bdir, manifest = _read_backup_manifest(paths, ctx, bid)
                        entry = next((e for e in manifest.get("Before", []) if e["Path"] == str(p)), None)
                        if entry and entry.get("Existed") and classify_rule_hash(paths, entry.get("Sha256")) == "Custom":
                            restore_bytes = (bdir / entry["Payload"]).read_bytes()
                    except Exception:
                        pass
                after_h = sha256_bytes(restore_bytes) if restore_bytes is not None else None
                if ch != after_h:
                    changes.append({"path": p, "bytes": restore_bytes, "before": ch, "after": after_h})

    elif operation == "Restore":
        if not state:
            raise RuntimeError("当前作用域还没有本工具创建的备份。")
        restoring_id = str(state["FirstBackup"] if original else state["LastBackup"])
        bdir, manifest = _read_backup_manifest(paths, ctx, restoring_id)
        for entry in manifest.get("Before", []):
            epath = Path(entry["Path"])
            ch = sha256_file(epath)
            if ch == entry.get("Sha256"):
                continue
            ck = classify_rule_hash(paths, ch)
            after_entry = next((a for a in manifest.get("After", []) if a["Path"] == entry["Path"]), None)
            expected = after_entry.get("Sha256") if after_entry else None
            if ck == "Custom" and ch != expected and not replace_existing:
                raise RuntimeError(f"文件已被手工修改，已停止回滚：{epath}（如需强制覆盖请勾选“允许整份覆盖已有个人自定义规则”）")
            rbytes = (bdir / entry["Payload"]).read_bytes() if entry.get("Existed") else None
            changes.append({"path": epath, "bytes": rbytes, "before": ch, "after": entry.get("Sha256")})
    else:
        raise ValueError(f"未知规则操作：{operation}")

    if not changes:
        _log("[规则] 当前已是目标状态，无需改动。")
        return {"changed": False, "backup_id": "", "message": "无需改动：已是目标状态。"}

    backup_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19] + "-" + uuid.uuid4().hex[:8]
    backup_dir = assert_plain_path(paths.rules_data_dir / "backups" / backup_id)
    backup_dir.mkdir(parents=True, exist_ok=True)
    before_list = []
    after_list = []
    for idx, p in enumerate(ctx.paths):
        bh = sha256_file(p)
        payload = f"file-{idx:03d}.bin"
        existed = bh is not None
        if existed:
            raw = p.read_bytes()
            if sha256_bytes(raw) != bh:
                raise RuntimeError("备份前源文件发生变化，已中止。")
            atomic_write_bytes(backup_dir / payload, raw)
            if sha256_file(backup_dir / payload) != bh:
                raise RuntimeError("备份写入后哈希校验失败。")
        before_list.append({"Path": str(p), "Existed": existed, "Sha256": bh, "Payload": payload})
        ch_item = next((c for c in changes if c["path"] == p), None)
        after_list.append({"Path": str(p), "Sha256": ch_item["after"] if ch_item else bh})

    manifest = {
        "SchemaVersion": 1,
        "Id": backup_id,
        "CreatedAt": datetime.now(timezone.utc).isoformat(),
        "Scope": ctx.scope,
        "Root": str(ctx.root),
        "Target": str(ctx.target),
        "Action": operation,
        "Preset": preset_id,
        "Restoring": restoring_id,
        "Before": before_list,
        "After": after_list,
    }
    write_json(backup_dir / "manifest.json", manifest)

    applied: list[Path] = []
    try:
        for c in changes:
            assert_plain_path(c["path"])
            atomic_write_bytes(c["path"], c["bytes"])
            if sha256_file(c["path"]) != c["after"]:
                raise RuntimeError(f"写后哈希校验失败：{c['path']}")
            applied.append(c["path"])
            _log(f"[规则] 已更新：{c['path']}")
    except Exception as exc:
        for ap in applied:
            bentry = next((b for b in before_list if b["Path"] == str(ap)), None)
            if bentry:
                try:
                    raw = (backup_dir / bentry["Payload"]).read_bytes() if bentry["Existed"] else None
                    atomic_write_bytes(ap, raw)
                except Exception:
                    pass
        raise RuntimeError(f"规则切换失败（已自动回滚）：{exc}") from exc

    first_backup = state["FirstBackup"] if (state and state.get("FirstBackup")) else backup_id
    personal_backup = state.get("PersonalBackup") if state else None
    target_before = next((b for b in before_list if b["Path"] == str(ctx.target)), None)
    if operation == "Install" and target_before and classify_rule_hash(paths, target_before["Sha256"]) == "Custom":
        personal_backup = backup_id

    active_hash = sha256_file(ctx.target)
    new_state = {
        "SchemaVersion": 1,
        "Scope": ctx.scope,
        "Root": str(ctx.root),
        "Target": str(ctx.target),
        "Active": classify_rule_hash(paths, active_hash),
        "ActiveHash": active_hash,
        "FirstBackup": first_backup,
        "PersonalBackup": personal_backup,
        "LastBackup": backup_id,
        "ChangedAt": datetime.now(timezone.utc).isoformat(),
    }
    write_json(ctx.state_path, new_state)
    write_json(backup_dir / "committed.json", {"CommittedAt": datetime.now(timezone.utc).isoformat()})
    _log(f"[规则] 切换完成并已校验（备份编号：{backup_id}）。请重开项目或新建对话生效。")
    return {"changed": True, "backup_id": backup_id, "active": new_state["Active"], "message": f"操作完成（备份编号：{backup_id}）"}
