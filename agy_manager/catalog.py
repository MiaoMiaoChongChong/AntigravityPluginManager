"""Plugin catalog, external JSON feed storage, persistent settings, and installed plugin scanner."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .paths import AppPaths, build_default_paths, read_json, write_json

DEFAULT_SETTINGS: dict[str, Any] = {
    "proxy_mode": "auto",  # auto | custom | none
    "custom_proxy": "",
    "github_token": "",
    "antigravity_dir": "",
    "plugins_dir": "",
    "scratch_dir": "",
    "enable_cdp_args": True,
    "preferred_socks_port": 0,
    "theme": "dark",
}


@dataclass
class BuiltinPluginSpec:
    id: str
    name: str
    category: str  # client_patch
    repo: str
    branch: str
    description: str
    install_type: str  # proxy_release | localization
    needs_restart: bool
    homepage: str


BUILTIN_PLUGINS: list[BuiltinPluginSpec] = [
    BuiltinPluginSpec(
        id="proxy",
        name="反重力代理补丁 (antigravity-proxy)",
        category="client_patch",
        repo="yuaotian/antigravity-proxy",
        branch="releases",
        description="为 Antigravity 客户端注入本地 SOCKS5 代理（version.dll + config.json），自动检测端口并校验 SHA256。",
        install_type="proxy_release",
        needs_restart=True,
        homepage="https://github.com/yuaotian/antigravity-proxy",
    ),
    BuiltinPluginSpec(
        id="localization",
        name="中文汉化补丁 (Chinese Localization)",
        category="client_patch",
        repo="antigravity-cn-community/Antigravity-Chinese-Localization",
        branch="master",
        description="自动匹配当前 Antigravity 客户端版本下载预制 app.asar.ready 汉化包，版本不匹配时自动保护防白屏。",
        install_type="localization",
        needs_restart=True,
        homepage="https://github.com/antigravity-cn-community/Antigravity-Chinese-Localization",
    ),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_settings(paths: AppPaths) -> dict[str, Any]:
    paths.ensure_manager_dirs()
    saved = read_json(paths.settings_file, default={})
    merged = dict(DEFAULT_SETTINGS)
    if isinstance(saved, dict):
        for k, v in saved.items():
            if k in merged:
                merged[k] = v
    return merged


def save_settings(paths: AppPaths, updates: dict[str, Any]) -> dict[str, Any]:
    paths.ensure_manager_dirs()
    current = load_settings(paths)
    for k, v in updates.items():
        if k in DEFAULT_SETTINGS:
            current[k] = v
    write_json(paths.settings_file, current)
    return current


def resolve_effective_paths(base_paths: Optional[AppPaths] = None) -> tuple[AppPaths, dict[str, Any]]:
    base = base_paths or build_default_paths()
    settings = load_settings(base)
    agy_dir = Path(settings["antigravity_dir"]).resolve() if settings.get("antigravity_dir") else base.antigravity_dir
    plug_dir = Path(settings["plugins_dir"]).resolve() if settings.get("plugins_dir") else base.plugins_dir
    scr_dir = Path(settings["scratch_dir"]).resolve() if settings.get("scratch_dir") else base.scratch_dir
    effective = build_default_paths(
        profile_root=base.profile_root,
        local_appdata=base.local_appdata,
        antigravity_dir=agy_dir,
        plugins_dir=plug_dir,
        scratch_dir=scr_dir,
        manager_data_dir=base.manager_data_dir,
    )
    effective.ensure_manager_dirs()
    return effective, settings


def load_registry(paths: AppPaths) -> dict[str, Any]:
    paths.ensure_manager_dirs()
    data = read_json(paths.registry_file, default=None)
    if not isinstance(data, dict):
        data = {"schemaVersion": 2, "builtin": {}, "custom": [], "feeds": []}
    data.setdefault("schemaVersion", 2)
    data.setdefault("builtin", {})
    data.setdefault("custom", [])
    data.setdefault("feeds", [])
    return data


def save_registry(paths: AppPaths, registry: dict[str, Any]) -> None:
    paths.ensure_manager_dirs()
    write_json(paths.registry_file, registry)


def upsert_custom_item(paths: AppPaths, item: dict[str, Any]) -> dict[str, Any]:
    reg = load_registry(paths)
    custom: list[dict[str, Any]] = reg.get("custom", [])
    item_id = item["id"]
    replaced = False
    for idx, existing in enumerate(custom):
        if existing.get("id") == item_id:
            custom[idx] = item
            replaced = True
            break
    if not replaced:
        custom.append(item)
    reg["custom"] = custom
    save_registry(paths, reg)
    return item


def remove_custom_item(paths: AppPaths, item_id: str) -> bool:
    reg = load_registry(paths)
    custom: list[dict[str, Any]] = reg.get("custom", [])
    new_list = [x for x in custom if x.get("id") != item_id]
    if len(new_list) == len(custom):
        return False
    reg["custom"] = new_list
    save_registry(paths, reg)
    return True


def normalize_feed_document(raw_data: Any, source_label: str, source_type: str, source_ref: str) -> dict[str, Any]:
    """Validate and normalize an external JSON plugin catalog feed."""
    if not isinstance(raw_data, dict):
        raise ValueError("外部清单 JSON 根节点必须是对象（{ ... }）。")
    plugins_raw = raw_data.get("plugins")
    if not isinstance(plugins_raw, list):
        raise ValueError("外部清单 JSON 缺少有效的 plugins 数组。")

    normalized_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(plugins_raw):
        if not isinstance(entry, dict):
            continue
        repo = str(entry.get("repo") or "").strip()
        if not repo:
            continue
        raw_id = str(entry.get("id") or f"item-{idx + 1}").strip()
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_id).strip("-") or f"item-{idx + 1}"
        if safe_id in seen_ids:
            safe_id = f"{safe_id}-{idx + 1}"
        seen_ids.add(safe_id)
        kind = str(entry.get("kind") or "auto").strip().lower()
        if kind not in ("auto", "native_plugin", "skill", "rule", "script_repo"):
            kind = "auto"
        tags_raw = entry.get("tags")
        tags = [str(t).strip() for t in tags_raw if str(t).strip()][:6] if isinstance(tags_raw, list) else []
        normalized_items.append(
            {
                "id": safe_id,
                "name": str(entry.get("name") or repo).strip(),
                "repo": repo,
                "branch": str(entry.get("branch") or "").strip(),
                "rel_path": str(entry.get("path") or entry.get("rel_path") or "").strip().strip("/"),
                "target_name": str(entry.get("target_name") or "").strip(),
                "kind": kind,
                "description": str(entry.get("description") or "").strip(),
                "author": str(entry.get("author") or "").strip(),
                "homepage": str(entry.get("homepage") or "").strip(),
                "tags": tags,
            }
        )

    if not normalized_items:
        raise ValueError("外部清单 JSON 的 plugins 数组中没有包含有效 repo 的条目。")

    feed_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw_data.get("id") or source_label)).strip("-").lower()
    if not feed_id:
        feed_id = f"feed-{int(datetime.now().timestamp())}"

    return {
        "id": feed_id,
        "name": str(raw_data.get("name") or source_label).strip(),
        "description": str(raw_data.get("description") or "").strip(),
        "source_type": source_type,  # url | local
        "source_ref": source_ref,
        "updated_at": utc_now_iso(),
        "plugins": normalized_items,
    }


def upsert_feed(paths: AppPaths, feed: dict[str, Any]) -> dict[str, Any]:
    reg = load_registry(paths)
    feeds: list[dict[str, Any]] = reg.get("feeds", [])
    replaced = False
    for idx, existing in enumerate(feeds):
        if existing.get("id") == feed["id"] or (
            feed.get("source_type") == "url" and existing.get("source_ref") == feed.get("source_ref")
        ):
            feeds[idx] = feed
            replaced = True
            break
    if not replaced:
        feeds.append(feed)
    reg["feeds"] = feeds
    save_registry(paths, reg)
    return feed


def remove_feed(paths: AppPaths, feed_id: str) -> bool:
    reg = load_registry(paths)
    feeds: list[dict[str, Any]] = reg.get("feeds", [])
    new_list = [f for f in feeds if f.get("id") != feed_id]
    if len(new_list) == len(feeds):
        return False
    reg["feeds"] = new_list
    save_registry(paths, reg)
    return True


def strip_jsonc(raw: str) -> str:
    """Strip // and /* */ comments and trailing commas for plugin.json (JSONC)."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    escape = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
                i += 2
                while i < n and raw[i] not in ("\r", "\n"):
                    i += 1
            elif ch == "/" and i + 1 < n and raw[i + 1] == "*":
                i += 2
                while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                out.append(ch)
                i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def parse_plugin_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        return {}
    try:
        raw = manifest_path.read_text(encoding="utf-8-sig")
        data = json.loads(strip_jsonc(raw))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def scan_installed_plugins(paths: AppPaths) -> list[dict[str, Any]]:
    """Inspect all plugins installed under ~/.gemini/config/plugins."""
    results: list[dict[str, Any]] = []
    try:
        if not paths.plugins_dir.is_dir():
            return results
        children = sorted(paths.plugins_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return results

    reg = load_registry(paths)
    managed_items: dict[str, dict[str, Any]] = {}
    for c in reg.get("custom", []):
        if c.get("kind") == "native_plugin" and c.get("target_dir_name"):
            managed_items[c["target_dir_name"]] = c

    for child in children:
        if not child.is_dir():
            continue
        manifest_file = child / "plugin.json"
        manifest = parse_plugin_manifest(manifest_file)
        skills = [p.parent.name for p in (child / "skills").glob("*/SKILL.md")] if (child / "skills").is_dir() else []
        agents = [p.stem for p in (child / "agents").glob("*.md")] if (child / "agents").is_dir() else []
        sidecars = [p.name for p in (child / "sidecars").iterdir() if p.is_dir()] if (child / "sidecars").is_dir() else []
        has_rules = (child / "rules" / "AGENTS.md").is_file()
        has_hooks = (child / "hooks.json").is_file()
        has_mcp = (child / "mcp_config.json").is_file()
        has_pet_root = (child / ".pet_root").is_file()

        author_raw = manifest.get("author")
        if isinstance(author_raw, dict):
            author = str(author_raw.get("name") or "")
        elif isinstance(author_raw, str):
            author = author_raw
        else:
            author = ""

        repo_raw = manifest.get("repository")
        if isinstance(repo_raw, dict):
            repo_url = str(repo_raw.get("url") or "")
        elif isinstance(repo_raw, str):
            repo_url = repo_raw
        else:
            repo_url = ""

        bound = managed_items.get(child.name)
        source_tag = f"GitHub ({bound.get('repo', '')})" if bound else "外部 / 市场插件"

        results.append(
            {
                "dir": child.name,
                "path": str(child),
                "has_manifest": manifest_file.is_file(),
                "name": str(manifest.get("name") or child.name),
                "display_name": str(manifest.get("displayName") or manifest.get("name") or child.name),
                "version": str(manifest.get("version") or ""),
                "description": str(manifest.get("description") or ""),
                "author": author,
                "repository": repo_url,
                "skills": skills,
                "agents": agents,
                "sidecars": sidecars,
                "has_rules": has_rules,
                "has_hooks": has_hooks,
                "has_mcp": has_mcp,
                "has_pet_root": has_pet_root,
                "source_tag": source_tag,
                "managed": bound is not None,
                "bound_item_id": str(bound.get("id") or "") if bound else "",
                "bound_repo": str(bound.get("repo") or "") if bound else "",
                "bound_branch": str(bound.get("branch") or "") if bound else "",
                "bound_rel_path": str(bound.get("rel_path") or "") if bound else "",
            }
        )
    return results


def builtin_specs_as_dicts() -> list[dict[str, Any]]:
    return [asdict(s) for s in BUILTIN_PLUGINS]
