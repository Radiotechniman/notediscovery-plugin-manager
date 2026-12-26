"""Core PluginManager orchestrating catalog, monorepo sources, installs, diffs, backups & updates."""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from .config import AppConfig, BUNDLED_CATALOG_PATH
from .docker_client import DockerRestartClient
from .github_client import GitHubClient, GitHubError, make_plugin_slug, parse_repo_input, sanitize_rel_path
from .log_bus import LogBus
from .notediscovery_client import NoteDiscoveryClient
from .notifier import WebhookNotifier
from .plugin_inspector import (
    compare_versions,
    compute_file_sha256,
    compute_sha256,
    inspect_plugin_file,
    inspect_plugin_source,
)


_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_id(plugin_id: str) -> str:
    clean = (plugin_id or "").strip()
    if not _SAFE_ID_RE.match(clean):
        raise ValueError(f"Invalid plugin ID '{plugin_id}'. Use letters, digits, '_' or '-'.")
    return clean


def _validate_target_name(name: str, install_mode: str = "file") -> str:
    clean = (name or "").strip()
    if "/" in clean or "\\" in clean or ".." in clean or not _SAFE_FILENAME_RE.match(clean):
        raise ValueError(f"Invalid target filename '{name}'.")
    if install_mode == "file" and not clean.endswith(".py"):
        clean = clean + ".py"
    return clean


def _ensure_within(base: Path, target: Path) -> Path:
    resolved_base = base.resolve()
    resolved_target = target.resolve()
    if resolved_base != resolved_target and resolved_base not in resolved_target.parents:
        raise ValueError(f"Path '{target}' escapes allowed directory '{base}'.")
    return resolved_target


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.ndpm.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def _atomic_write_json(target: Path, payload: Any) -> None:
    _atomic_write_text(target, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


class PluginManager:
    """Manages NoteDiscovery plugins in a shared plugins/ directory from a sidecar container."""

    def __init__(
        self,
        config: AppConfig,
        logs: LogBus,
        github: Optional[GitHubClient] = None,
        notifier: Optional[WebhookNotifier] = None,
        nd_client: Optional[NoteDiscoveryClient] = None,
    ) -> None:
        self.config = config
        self.logs = logs
        self.github = github or GitHubClient(token_provider=lambda: str(self.config.get("githubToken") or ""))
        self.notifier = notifier or WebhookNotifier()
        self.nd_client = nd_client or NoteDiscoveryClient()
        self._lock = threading.RLock()
        self._op_lock = threading.Lock()

        self._default_catalog: Dict[str, Any] = {"schemaVersion": 1, "sources": [], "plugins": []}
        self._custom_data: Dict[str, Any] = {"schemaVersion": 1, "sources": [], "plugins": []}
        self._state: Dict[str, Any] = self._empty_state()

        self._load_all()

    @staticmethod
    def _empty_state() -> Dict[str, Any]:
        return {
            "schemaVersion": 1,
            "installed": {},
            "sourceDiscovered": {},
            "restartRequired": False,
            "pendingRestartPlugins": [],
            "lastCheckAt": "",
            "lastCatalogRefreshAt": "",
        }

    @property
    def default_catalog_cache_path(self) -> Path:
        return self.config.data_dir / "default_plugins.json"

    @property
    def custom_plugins_path(self) -> Path:
        return self.config.data_dir / "custom_plugins.json"

    @property
    def state_path(self) -> Path:
        return self.config.data_dir / "state.json"

    def _docker_client(self) -> DockerRestartClient:
        return DockerRestartClient(
            container_name=str(self.config.get("notediscoveryContainer") or ""),
            docker_host=str(self.config.get("dockerHost") or ""),
        )

    def _load_all(self) -> None:
        with self._lock:
            self.config.ensure_directories()
            # Load default catalog (cached in DATA_DIR first, fallback to bundled default_plugins.json)
            loaded_default = None
            for candidate in (self.default_catalog_cache_path, BUNDLED_CATALOG_PATH):
                if candidate.exists():
                    try:
                        data = json.loads(candidate.read_text(encoding="utf-8"))
                        if isinstance(data, dict):
                            loaded_default = data
                            break
                    except (OSError, json.JSONDecodeError):
                        continue
            if loaded_default is not None:
                self._default_catalog = {
                    "schemaVersion": loaded_default.get("schemaVersion", 1),
                    "updatedAt": loaded_default.get("updatedAt", ""),
                    "sources": list(loaded_default.get("sources") or []),
                    "plugins": list(loaded_default.get("plugins") or []),
                }

            # Load custom plugins & sources
            if self.custom_plugins_path.exists():
                try:
                    data = json.loads(self.custom_plugins_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._custom_data = {
                            "schemaVersion": data.get("schemaVersion", 1),
                            "sources": list(data.get("sources") or []),
                            "plugins": list(data.get("plugins") or []),
                        }
                except (OSError, json.JSONDecodeError):
                    self._custom_data = {"schemaVersion": 1, "sources": [], "plugins": []}
            else:
                _atomic_write_json(self.custom_plugins_path, self._custom_data)

            # Load state
            if self.state_path.exists():
                try:
                    data = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        merged = self._empty_state()
                        merged.update(data)
                        if not isinstance(merged.get("installed"), dict):
                            merged["installed"] = {}
                        if not isinstance(merged.get("sourceDiscovered"), dict):
                            merged["sourceDiscovered"] = {}
                        if not isinstance(merged.get("pendingRestartPlugins"), list):
                            merged["pendingRestartPlugins"] = []
                        self._state = merged
                except (OSError, json.JSONDecodeError):
                    self._state = self._empty_state()
            else:
                self._save_state()

    def _save_custom(self) -> None:
        _atomic_write_json(self.custom_plugins_path, self._custom_data)

    def _save_state(self) -> None:
        _atomic_write_json(self.state_path, self._state)

    def _mark_restart_required(self, plugin_id: str) -> None:
        self._state["restartRequired"] = True
        pending = self._state.setdefault("pendingRestartPlugins", [])
        if plugin_id not in pending:
            pending.append(plugin_id)

    def _notify(self, event: str, title: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        webhook_url = str(self.config.get("webhookUrl") or "")
        allowed = list(self.config.get("webhookEvents") or [])
        if not webhook_url:
            return
        res = self.notifier.send(
            webhook_url=webhook_url,
            event=event,
            title=title,
            message=message,
            details=details,
            allowed_events=allowed,
        )
        if not res.get("sent") and res.get("error"):
            self.logs.warn(f"Webhook delivery failed ({event}): {res['error']}")

    # ------------------------------------------------------------------
    # Catalog & Sources helpers
    # ------------------------------------------------------------------

    def _all_sources(self) -> List[Dict[str, Any]]:
        sources: List[Dict[str, Any]] = []
        seen = set()
        for origin, raw_list in (
            ("default", self._default_catalog.get("sources") or []),
            ("custom", self._custom_data.get("sources") or []),
        ):
            for item in raw_list:
                if not isinstance(item, dict) or not item.get("repo"):
                    continue
                sid = str(item.get("id") or f"{item['repo']}:{item.get('subpath', '')}")
                if sid in seen:
                    continue
                seen.add(sid)
                sources.append(
                    {
                        "id": sid,
                        "name": item.get("name") or item["repo"],
                        "repo": item["repo"],
                        "ref": item.get("ref") or "",
                        "subpath": sanitize_rel_path(item.get("subpath") or ""),
                        "description": item.get("description") or "",
                        "origin": origin,
                    }
                )
        return sources

    def _all_catalog_plugins_map(self) -> Dict[str, Dict[str, Any]]:
        """Merge default catalog, source-discovered plugins, and custom plugins (custom takes priority)."""
        merged: Dict[str, Dict[str, Any]] = {}

        def insert(entry: Dict[str, Any], origin: str, source_name: str = "") -> None:
            pid = entry.get("id") or make_plugin_slug(
                entry.get("filePath") or entry.get("targetName") or "",
                entry.get("subpath") or "",
            )
            file_path = sanitize_rel_path(entry.get("filePath") or "")
            subpath = sanitize_rel_path(entry.get("subpath") or "")
            install_mode = "directory" if entry.get("installMode") == "directory" else "file"
            default_target = (
                PurePosixPath(subpath).name
                if install_mode == "directory" and subpath
                else (PurePosixPath(file_path).name if file_path else f"{pid}.py")
            )
            target_name = _validate_target_name(entry.get("targetName") or default_target, install_mode)

            normalized = {
                "id": pid,
                "name": entry.get("name") or pid.replace("_", " ").title(),
                "description": entry.get("description") or "",
                "repo": entry.get("repo") or "",
                "ref": entry.get("ref") or "",
                "subpath": subpath,
                "filePath": file_path,
                "targetName": target_name,
                "installMode": install_mode,
                "origin": origin,
                "sourceName": source_name or entry.get("sourceName") or "",
                "remoteVersion": entry.get("version") or entry.get("remoteVersion") or "",
                "hooks": list(entry.get("hooks") or []),
                "hasRoutes": bool(entry.get("hasRoutes", False)),
                "envVars": list(entry.get("envVars") or []),
                "readmePath": entry.get("readmePath") or "",
                "configExamplePath": entry.get("configExamplePath") or "",
            }
            if pid in merged:
                # Preserve richer metadata when merging
                prev = merged[pid]
                for key in ("description", "remoteVersion", "readmePath", "configExamplePath"):
                    if not normalized[key] and prev.get(key):
                        normalized[key] = prev[key]
                for key in ("hooks", "envVars"):
                    if not normalized[key] and prev.get(key):
                        normalized[key] = prev[key]
                if not normalized["hasRoutes"] and prev.get("hasRoutes"):
                    normalized["hasRoutes"] = True
            merged[pid] = normalized

        # 1. Source-discovered plugins (lowest priority so curated/custom entries can override)
        source_names = {s["id"]: s["name"] for s in self._all_sources()}
        for sid, items in (self._state.get("sourceDiscovered") or {}).items():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and item.get("repo") and item.get("filePath"):
                    insert(item, "source", source_names.get(sid, sid))

        # 2. Default catalog curated entries
        for item in self._default_catalog.get("plugins") or []:
            if isinstance(item, dict) and item.get("repo"):
                insert(item, "default")

        # 3. Custom plugins (highest priority)
        for item in self._custom_data.get("plugins") or []:
            if isinstance(item, dict) and item.get("repo"):
                insert(item, "custom")

        return merged

    def _find_plugin_spec(self, plugin_id: str) -> Optional[Dict[str, Any]]:
        catalog = self._all_catalog_plugins_map()
        if plugin_id in catalog:
            return catalog[plugin_id]
        inst = (self._state.get("installed") or {}).get(plugin_id)
        if isinstance(inst, dict) and inst.get("repo"):
            return {
                "id": plugin_id,
                "name": inst.get("name") or plugin_id,
                "description": inst.get("description") or "",
                "repo": inst.get("repo") or "",
                "ref": inst.get("ref") or "",
                "subpath": inst.get("subpath") or "",
                "filePath": inst.get("filePath") or "",
                "targetName": inst.get("targetName") or f"{plugin_id}.py",
                "installMode": inst.get("installMode") or "file",
                "origin": inst.get("origin") or "custom",
            }
        return None

    # ------------------------------------------------------------------
    # Disk scanning (PLUGINS_DIR + DATA_DIR/disabled)
    # ------------------------------------------------------------------

    def _scan_disk_plugins(self) -> Dict[str, Dict[str, Any]]:
        """Inspect actual files on disk in PLUGINS_DIR (enabled) and DATA_DIR/disabled (disabled)."""
        disk: Dict[str, Dict[str, Any]] = {}

        def scan_dir(directory: Path, is_enabled: bool) -> None:
            if not directory.exists():
                return
            for entry in sorted(directory.iterdir()):
                if entry.name.startswith(".") or entry.name == "__pycache__":
                    continue
                if entry.is_file() and entry.suffix == ".py":
                    pid = entry.stem
                    insp = inspect_plugin_file(entry)
                    disk[pid] = {
                        "id": pid,
                        "path": str(entry),
                        "targetName": entry.name,
                        "installMode": "file",
                        "enabled": is_enabled,
                        "sizeBytes": entry.stat().st_size,
                        "modifiedAt": datetime.fromtimestamp(
                            entry.stat().st_mtime, tz=timezone.utc
                        ).isoformat(),
                        "inspection": insp.to_dict(),
                    }
                elif entry.is_dir() and (entry / "__init__.py").exists():
                    # Optional package-style plugin directory
                    pid = entry.name
                    py_files = [
                        p
                        for p in sorted(entry.glob("*.py"))
                        if p.name != "__init__.py" and not p.name.startswith("test_")
                    ]
                    main_py = py_files[0] if py_files else (entry / "__init__.py")
                    insp = inspect_plugin_file(main_py)
                    disk[pid] = {
                        "id": pid,
                        "path": str(entry),
                        "targetName": entry.name,
                        "installMode": "directory",
                        "enabled": is_enabled,
                        "sizeBytes": sum(f.stat().st_size for f in entry.rglob("*") if f.is_file()),
                        "modifiedAt": datetime.fromtimestamp(
                            entry.stat().st_mtime, tz=timezone.utc
                        ).isoformat(),
                        "inspection": insp.to_dict(),
                    }

        scan_dir(self.config.disabled_dir, is_enabled=False)
        # Active plugins_dir overrides disabled if both somehow exist
        scan_dir(self.config.plugins_dir, is_enabled=True)
        return disk

    def _list_backup_count(self, plugin_id: str) -> int:
        bdir = self.config.backups_dir / plugin_id
        if not bdir.exists():
            return 0
        return sum(1 for item in bdir.iterdir() if item.is_dir())

    # ------------------------------------------------------------------
    # Overview / Status API
    # ------------------------------------------------------------------

    def list_overview(self, probe_live: bool = False) -> Dict[str, Any]:
        with self._lock:
            disk = self._scan_disk_plugins()
            catalog = self._all_catalog_plugins_map()
            installed_state: Dict[str, Any] = self._state.get("installed") or {}
            nd_url = str(self.config.get("notediscoveryUrl") or "")
            nd_cfg_path = str(self.config.get("notediscoveryConfig") or "")

            installed_list: List[Dict[str, Any]] = []
            handled_ids = set()

            # 1. Tracked installed plugins (present on disk)
            for pid, rec in list(installed_state.items()):
                disk_info = disk.get(pid)
                if disk_info is None:
                    # Removed externally from disk — mark missing rather than silently losing metadata
                    continue
                handled_ids.add(pid)
                insp = disk_info["inspection"]
                cat = catalog.get(pid, {})
                actual_sha = insp.get("sha256", "")
                recorded_sha = rec.get("installedSha256", "")
                locally_modified = bool(recorded_sha and actual_sha and recorded_sha != actual_sha)

                live_status = (
                    self.nd_client.probe_plugin_status(nd_url, pid)
                    if (probe_live and nd_url and disk_info["enabled"])
                    else None
                )

                installed_list.append(
                    {
                        "id": pid,
                        "name": insp.get("name") or rec.get("name") or cat.get("name") or pid,
                        "description": insp.get("description") or rec.get("description") or cat.get("description") or "",
                        "managed": True,
                        "origin": cat.get("origin") or rec.get("origin") or "custom",
                        "sourceName": cat.get("sourceName") or "",
                        "repo": rec.get("repo") or cat.get("repo") or "",
                        "ref": rec.get("ref") or cat.get("ref") or "",
                        "subpath": rec.get("subpath") or cat.get("subpath") or "",
                        "filePath": rec.get("filePath") or cat.get("filePath") or "",
                        "targetName": disk_info["targetName"],
                        "installMode": disk_info["installMode"],
                        "enabled": disk_info["enabled"],
                        "installedVersion": insp.get("version") or rec.get("installedVersion") or "",
                        "installedCommitSha": rec.get("installedCommitSha") or "",
                        "installedSha256": recorded_sha,
                        "actualSha256": actual_sha,
                        "locallyModified": locally_modified,
                        "remoteVersion": rec.get("remoteVersion") or cat.get("remoteVersion") or "",
                        "remoteCommitSha": rec.get("remoteCommitSha") or "",
                        "remoteCommitMessage": rec.get("remoteCommitMessage") or "",
                        "remoteCommitDate": rec.get("remoteCommitDate") or "",
                        "updateAvailable": bool(rec.get("updateAvailable", False)),
                        "autoUpdate": bool(rec.get("autoUpdate", False)),
                        "installedAt": rec.get("installedAt") or "",
                        "updatedAt": rec.get("updatedAt") or "",
                        "hooks": insp.get("hooks") or [],
                        "hasRoutes": bool(insp.get("hasRoutes", False)),
                        "envVars": insp.get("envVars") or [],
                        "valid": bool(insp.get("valid", True)),
                        "validationError": insp.get("error") or "",
                        "lineCount": insp.get("lineCount", 0),
                        "sizeBytes": disk_info["sizeBytes"],
                        "backupCount": self._list_backup_count(pid),
                        "hasConfigBlock": self.nd_client.has_plugin_config_block(nd_cfg_path, pid),
                        "liveStatus": live_status,
                        "pendingRestart": pid in (self._state.get("pendingRestartPlugins") or []),
                    }
                )

            # 2. Unmanaged local plugins found in PLUGINS_DIR or disabled/
            for pid, disk_info in disk.items():
                if pid in handled_ids:
                    continue
                insp = disk_info["inspection"]
                cat = catalog.get(pid)
                live_status = (
                    self.nd_client.probe_plugin_status(nd_url, pid)
                    if (probe_live and nd_url and disk_info["enabled"])
                    else None
                )
                installed_list.append(
                    {
                        "id": pid,
                        "name": insp.get("name") or pid.replace("_", " ").title(),
                        "description": insp.get("description") or "",
                        "managed": False,
                        "origin": "local",
                        "sourceName": "",
                        "repo": cat["repo"] if cat else "",
                        "ref": cat["ref"] if cat else "",
                        "subpath": cat["subpath"] if cat else "",
                        "filePath": cat["filePath"] if cat else "",
                        "suggestedCatalogMatch": bool(cat),
                        "targetName": disk_info["targetName"],
                        "installMode": disk_info["installMode"],
                        "enabled": disk_info["enabled"],
                        "installedVersion": insp.get("version") or "",
                        "installedCommitSha": "",
                        "installedSha256": "",
                        "actualSha256": insp.get("sha256", ""),
                        "locallyModified": False,
                        "remoteVersion": cat.get("remoteVersion", "") if cat else "",
                        "remoteCommitSha": "",
                        "remoteCommitMessage": "",
                        "remoteCommitDate": "",
                        "updateAvailable": False,
                        "autoUpdate": False,
                        "installedAt": disk_info["modifiedAt"],
                        "updatedAt": disk_info["modifiedAt"],
                        "hooks": insp.get("hooks") or [],
                        "hasRoutes": bool(insp.get("hasRoutes", False)),
                        "envVars": insp.get("envVars") or [],
                        "valid": bool(insp.get("valid", True)),
                        "validationError": insp.get("error") or "",
                        "lineCount": insp.get("lineCount", 0),
                        "sizeBytes": disk_info["sizeBytes"],
                        "backupCount": self._list_backup_count(pid),
                        "hasConfigBlock": self.nd_client.has_plugin_config_block(nd_cfg_path, pid),
                        "liveStatus": live_status,
                        "pendingRestart": pid in (self._state.get("pendingRestartPlugins") or []),
                    }
                )

            installed_ids = {p["id"] for p in installed_list}
            installed_list.sort(key=lambda p: (not p["updateAvailable"], not p["enabled"], p["name"].lower()))

            # 3. Available catalog plugins (excluding already installed)
            available_list: List[Dict[str, Any]] = []
            for pid, entry in catalog.items():
                available_list.append(
                    {
                        **entry,
                        "installed": pid in installed_ids,
                    }
                )
            available_list.sort(key=lambda p: (p["installed"], p["name"].lower()))

            nd_status = self.nd_client.check_health(nd_url) if probe_live else {
                "configured": bool(nd_url),
                "online": None,
                "url": nd_url,
            }
            docker_status = self._docker_client().is_available()
            config_status = self.nd_client.config_status(nd_cfg_path)

            return {
                "installed": installed_list,
                "catalog": available_list,
                "sources": self._all_sources(),
                "summary": {
                    "installedCount": len(installed_list),
                    "enabledCount": sum(1 for p in installed_list if p["enabled"]),
                    "disabledCount": sum(1 for p in installed_list if not p["enabled"]),
                    "unmanagedCount": sum(1 for p in installed_list if not p["managed"]),
                    "updatesAvailable": sum(1 for p in installed_list if p["updateAvailable"]),
                    "catalogCount": len(available_list),
                    "sourcesCount": len(self._all_sources()),
                },
                "restartRequired": bool(self._state.get("restartRequired", False)),
                "pendingRestartPlugins": list(self._state.get("pendingRestartPlugins") or []),
                "lastCheckAt": self._state.get("lastCheckAt") or "",
                "lastCatalogRefreshAt": self._state.get("lastCatalogRefreshAt") or "",
                "githubRateLimit": dict(self.github.rate_limit),
                "notediscovery": nd_status,
                "docker": docker_status,
                "notediscoveryConfig": config_status,
            }

    # ------------------------------------------------------------------
    # Repository Scanner (pick 1 plugin from multi-plugin repos!)
    # ------------------------------------------------------------------

    def scan_repository(self, raw_input: str, ref: str = "", subpath: str = "") -> Dict[str, Any]:
        parsed = parse_repo_input(raw_input)
        effective_ref = (ref or "").strip() or parsed["ref"]
        effective_subpath = sanitize_rel_path(subpath) if subpath else parsed["subpath"]

        self.logs.info(
            f"Scanning GitHub repository {parsed['repo']}"
            + (f" ({effective_subpath})" if effective_subpath else "")
            + "..."
        )
        result = self.github.scan_repo_plugins(
            repo=parsed["repo"],
            ref=effective_ref,
            subpath=effective_subpath,
        )

        # If user pasted a direct blob URL to a specific .py file, mark it preselected
        direct_file = parsed.get("filePath") or ""
        with self._lock:
            disk = self._scan_disk_plugins()
            catalog = self._all_catalog_plugins_map()
            for p in result["plugins"]:
                p["installed"] = p["id"] in disk
                p["inCatalog"] = p["id"] in catalog
                p["preselected"] = bool(direct_file and p["filePath"] == direct_file)

        self.logs.success(
            f"Found {len(result['plugins'])} plugin(s) in {result['repo']}@{result['ref']}."
        )
        return result

    # ------------------------------------------------------------------
    # Custom Plugins & Sources
    # ------------------------------------------------------------------

    def add_custom_plugin(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raw_repo = str(payload.get("repo") or "").strip()
        if not raw_repo:
            raise ValueError("Missing 'repo' field.")
        parsed = parse_repo_input(raw_repo)
        repo = parsed["repo"]
        ref = str(payload.get("ref") or "").strip() or parsed["ref"]
        file_path = sanitize_rel_path(str(payload.get("filePath") or "")) or parsed["filePath"]
        subpath = sanitize_rel_path(str(payload.get("subpath") or "")) or parsed["subpath"]
        install_mode = "directory" if payload.get("installMode") == "directory" else "file"

        if install_mode == "file" and not file_path:
            # If user supplied only repo/subpath, scan and auto-pick if exactly 1 plugin exists
            scanned = self.github.scan_repo_plugins(repo, ref=ref, subpath=subpath)
            found = scanned["plugins"]
            if len(found) == 0:
                raise ValueError(f"No valid NoteDiscovery plugins found in {repo}.")
            if len(found) > 1:
                raise ValueError(
                    f"Multiple plugins ({len(found)}) found in {repo}. "
                    "Use the Repository Scanner to choose which specific plugin to add."
                )
            chosen = found[0]
            file_path = chosen["filePath"]
            subpath = chosen["subpath"]
            ref = chosen["ref"]
            payload = {**chosen, **payload}

        if not ref:
            ref = self.github.resolve_ref(repo)

        pid = _validate_id(
            str(payload.get("id") or "").strip() or make_plugin_slug(file_path, subpath)
        )
        default_target = (
            PurePosixPath(subpath).name
            if install_mode == "directory" and subpath
            else PurePosixPath(file_path).name
        )
        target_name = _validate_target_name(
            str(payload.get("targetName") or "").strip() or default_target,
            install_mode,
        )

        entry = {
            "id": pid,
            "name": str(payload.get("name") or "").strip() or pid.replace("_", " ").title(),
            "description": str(payload.get("description") or "").strip(),
            "repo": repo,
            "ref": ref,
            "subpath": subpath,
            "filePath": file_path,
            "targetName": target_name,
            "installMode": install_mode,
            "remoteVersion": str(payload.get("version") or payload.get("remoteVersion") or ""),
            "addedAt": _utc_now(),
        }

        with self._lock:
            plugins = self._custom_data.setdefault("plugins", [])
            plugins[:] = [p for p in plugins if p.get("id") != pid]
            plugins.append(entry)
            self._save_custom()

        self.logs.info(f"Added custom plugin '{entry['name']}' ({repo} -> {file_path or subpath}).")

        if payload.get("installNow"):
            install_result = self.install_or_update(pid, force=bool(payload.get("force", False)))
            return {"plugin": entry, "install": install_result}

        return {"plugin": entry}

    def remove_custom_plugin(self, plugin_id: str) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        with self._lock:
            plugins = self._custom_data.setdefault("plugins", [])
            before = len(plugins)
            plugins[:] = [p for p in plugins if p.get("id") != pid]
            if len(plugins) == before:
                raise KeyError(f"Custom plugin '{pid}' not found.")
            self._save_custom()
        self.logs.info(f"Removed '{pid}' from custom plugins list.")
        return {"removed": pid}

    def add_custom_source(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raw_repo = str(payload.get("repo") or "").strip()
        if not raw_repo:
            raise ValueError("Missing 'repo' field.")
        parsed = parse_repo_input(raw_repo)
        repo = parsed["repo"]
        ref = str(payload.get("ref") or "").strip() or parsed["ref"]
        subpath = sanitize_rel_path(str(payload.get("subpath") or "")) or parsed["subpath"]
        if not ref:
            ref = self.github.resolve_ref(repo)

        slug_base = f"{repo.replace('/', '-')}-{subpath.replace('/', '-')}" if subpath else repo.replace("/", "-")
        sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug_base).strip("-").lower()[:60]
        source = {
            "id": sid,
            "name": str(payload.get("name") or "").strip() or (f"{repo} ({subpath})" if subpath else repo),
            "repo": repo,
            "ref": ref,
            "subpath": subpath,
            "description": str(payload.get("description") or "").strip(),
        }

        with self._lock:
            sources = self._custom_data.setdefault("sources", [])
            sources[:] = [s for s in sources if s.get("id") != sid]
            sources.append(source)
            self._save_custom()

        self.logs.info(f"Added repository source '{source['name']}' ({repo}).")
        discovered = self._scan_single_source(source)
        return {"source": source, "discoveredCount": len(discovered)}

    def remove_custom_source(self, source_id: str) -> Dict[str, Any]:
        with self._lock:
            sources = self._custom_data.setdefault("sources", [])
            before = len(sources)
            sources[:] = [s for s in sources if s.get("id") != source_id]
            if len(sources) == before:
                raise KeyError(f"Custom source '{source_id}' not found.")
            self._save_custom()
            self._state.get("sourceDiscovered", {}).pop(source_id, None)
            self._save_state()
        self.logs.info(f"Removed custom repository source '{source_id}'.")
        return {"removed": source_id}

    def _scan_single_source(self, source: Dict[str, Any]) -> List[Dict[str, Any]]:
        try:
            res = self.github.scan_repo_plugins(
                repo=source["repo"],
                ref=source.get("ref") or "",
                subpath=source.get("subpath") or "",
            )
            plugins = res["plugins"]
            with self._lock:
                self._state.setdefault("sourceDiscovered", {})[source["id"]] = plugins
                self._save_state()
            return plugins
        except Exception as exc:
            self.logs.warn(f"Failed to scan source '{source['name']}': {exc}")
            return []

    def refresh_catalog(self) -> Dict[str, Any]:
        """Refresh remote default_plugins.json (if configured) and scan all repo sources."""
        catalog_url = str(self.config.get("defaultCatalogUrl") or "").strip()
        if catalog_url:
            self.logs.info(f"Refreshing default catalog from {catalog_url}...")
            try:
                remote = self.github.fetch_catalog(catalog_url)
                with self._lock:
                    self._default_catalog = {
                        "schemaVersion": remote.get("schemaVersion", 1),
                        "updatedAt": remote.get("updatedAt") or _utc_now(),
                        "sources": list(remote.get("sources") or []),
                        "plugins": list(remote.get("plugins") or []),
                    }
                    _atomic_write_json(self.default_catalog_cache_path, self._default_catalog)
                self.logs.success(
                    f"Default catalog refreshed ({len(self._default_catalog['plugins'])} plugins, "
                    f"{len(self._default_catalog['sources'])} sources)."
                )
            except Exception as exc:
                self.logs.error(f"Failed to refresh default catalog: {exc}")

        sources = self._all_sources()
        total_discovered = 0
        for src in sources:
            found = self._scan_single_source(src)
            total_discovered += len(found)
            self.logs.info(f"Source '{src['name']}': {len(found)} plugin(s) discovered.")

        with self._lock:
            self._state["lastCatalogRefreshAt"] = _utc_now()
            self._save_state()

        return {
            "sourcesScanned": len(sources),
            "pluginsDiscovered": total_discovered,
            "catalogTotal": len(self._all_catalog_plugins_map()),
        }

    # ------------------------------------------------------------------
    # Update Checking (Path-specific & Monorepo-safe!)
    # ------------------------------------------------------------------

    def check_updates(self, refresh_catalog: bool = False) -> Dict[str, Any]:
        if refresh_catalog:
            self.refresh_catalog()

        self.logs.info("Checking installed plugins for GitHub updates...")
        checked = 0
        updates_found: List[Dict[str, Any]] = []
        auto_updated: List[str] = []
        errors: List[str] = []

        with self._lock:
            disk = self._scan_disk_plugins()
            installed_items = list((self._state.get("installed") or {}).items())

        for pid, rec in installed_items:
            if pid not in disk:
                continue
            repo = rec.get("repo") or ""
            file_path = rec.get("filePath") or ""
            subpath = rec.get("subpath") or ""
            install_mode = rec.get("installMode") or "file"
            ref = rec.get("ref") or ""
            if not repo:
                continue

            checked += 1
            check_path = subpath if install_mode == "directory" else file_path
            try:
                resolved_ref = ref or self.github.resolve_ref(repo)
                commit = self.github.get_path_latest_commit(repo, check_path, ref=resolved_ref)
                if not commit:
                    continue

                remote_sha = commit["sha"]
                installed_commit = rec.get("installedCommitSha") or ""
                installed_hash = rec.get("installedSha256") or ""
                installed_ver = disk[pid]["inspection"].get("version") or rec.get("installedVersion") or ""

                remote_ver = rec.get("remoteVersion") or ""
                remote_hash = ""
                has_update = False

                if remote_sha != installed_commit or not installed_commit:
                    if install_mode == "file" and file_path:
                        remote_src = self.github.fetch_raw_file(repo, remote_sha, file_path)
                        remote_insp = inspect_plugin_source(remote_src, filename=PurePosixPath(file_path).name)
                        remote_ver = remote_insp.version or remote_ver
                        remote_hash = remote_insp.sha256
                        # Only mark update if file content actually differs (or version bumped)
                        if remote_hash != installed_hash:
                            has_update = True
                        elif compare_versions(installed_ver, remote_ver) < 0:
                            has_update = True
                    else:
                        has_update = remote_sha != installed_commit

                prev_notified_sha = rec.get("notifiedCommitSha") or ""
                with self._lock:
                    cur = self._state["installed"].get(pid)
                    if cur is not None:
                        cur["ref"] = resolved_ref
                        cur["remoteCommitSha"] = remote_sha
                        cur["remoteCommitMessage"] = commit["message"]
                        cur["remoteCommitDate"] = commit["date"]
                        cur["remoteVersion"] = remote_ver
                        cur["updateAvailable"] = has_update
                        self._save_state()

                if has_update:
                    updates_found.append(
                        {
                            "id": pid,
                            "name": rec.get("name") or pid,
                            "installedVersion": installed_ver,
                            "remoteVersion": remote_ver,
                            "commitSha": commit["shortSha"],
                            "commitMessage": commit["message"],
                        }
                    )
                    if remote_sha != prev_notified_sha:
                        self._notify(
                            event="update_available",
                            title=f"Plugin update available: {rec.get('name') or pid}",
                            message=(
                                f"{rec.get('name') or pid}: "
                                f"{installed_ver or (installed_commit[:7] or 'local')} -> "
                                f"{remote_ver or commit['shortSha']} ({commit['message']})"
                            ),
                            details={"pluginId": pid, "repo": repo, "commit": commit["shortSha"]},
                        )
                        with self._lock:
                            if pid in self._state["installed"]:
                                self._state["installed"][pid]["notifiedCommitSha"] = remote_sha
                                self._save_state()

                    # Per-plugin auto-update (skip if locally modified to protect user edits)
                    actual_sha = disk[pid]["inspection"].get("sha256", "")
                    locally_modified = bool(installed_hash and actual_sha and installed_hash != actual_sha)
                    if rec.get("autoUpdate") and not locally_modified:
                        self.logs.info(f"Auto-updating '{pid}'...")
                        try:
                            self.install_or_update(pid, force=False, is_auto=True)
                            auto_updated.append(pid)
                        except Exception as exc:
                            self.logs.error(f"Auto-update failed for '{pid}': {exc}")
                            errors.append(f"{pid}: {exc}")
                    elif rec.get("autoUpdate") and locally_modified:
                        self.logs.warn(
                            f"Skipping auto-update for '{pid}' because the file was modified locally."
                        )

            except Exception as exc:
                self.logs.warn(f"Update check failed for '{pid}': {exc}")
                errors.append(f"{pid}: {exc}")

        with self._lock:
            self._state["lastCheckAt"] = _utc_now()
            self._save_state()

        self.logs.success(
            f"Update check finished: {len(updates_found)} update(s) across {checked} managed plugin(s)."
        )
        return {
            "checked": checked,
            "updatesAvailable": len(updates_found),
            "updates": updates_found,
            "autoUpdated": auto_updated,
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # Code Diff Preview & Docs / Config Helper
    # ------------------------------------------------------------------

    def get_plugin_diff(self, plugin_id: str) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        with self._lock:
            disk = self._scan_disk_plugins()
            rec = (self._state.get("installed") or {}).get(pid)
            spec = self._find_plugin_spec(pid)

        if not spec or not spec.get("repo"):
            raise ValueError(f"Plugin '{pid}' is not linked to a GitHub repository.")
        if spec.get("installMode") == "directory":
            raise ValueError("Code diff preview is only supported for single-file (.py) plugins.")

        repo = spec["repo"]
        ref = spec.get("ref") or self.github.resolve_ref(repo)
        file_path = spec.get("filePath") or ""
        if not file_path:
            raise ValueError(f"Plugin '{pid}' has no filePath configured.")

        remote_source = self.github.fetch_raw_file(repo, ref, file_path)
        remote_insp = inspect_plugin_source(remote_source, filename=PurePosixPath(file_path).name)

        local_source = ""
        local_version = ""
        locally_modified = False
        if pid in disk:
            local_path = Path(disk[pid]["path"])
            local_source = local_path.read_text(encoding="utf-8")
            local_version = disk[pid]["inspection"].get("version") or ""
            if rec and rec.get("installedSha256"):
                locally_modified = compute_sha256(local_source.encode("utf-8")) != rec["installedSha256"]

        diff_lines = list(
            difflib.unified_diff(
                local_source.splitlines(),
                remote_source.splitlines(),
                fromfile=f"installed/{spec['targetName']}",
                tofile=f"{repo}@{ref}/{file_path}",
                lineterm="",
                n=3,
            )
        )
        added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))

        return {
            "id": pid,
            "repo": repo,
            "ref": ref,
            "filePath": file_path,
            "currentVersion": local_version,
            "remoteVersion": remote_insp.version,
            "remoteValid": remote_insp.valid and remote_insp.has_plugin_class,
            "remoteError": remote_insp.error,
            "locallyModified": locally_modified,
            "identical": len(diff_lines) == 0,
            "addedLines": added,
            "removedLines": removed,
            "diff": "\n".join(diff_lines),
        }

    def get_plugin_docs(self, plugin_id: str, refresh: bool = False) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        cache_dir = self.config.cache_dir / pid
        cache_meta_path = cache_dir / "docs.json"

        with self._lock:
            disk = self._scan_disk_plugins()
            spec = self._find_plugin_spec(pid)
            nd_cfg_path = str(self.config.get("notediscoveryConfig") or "")

        local_insp = disk[pid]["inspection"] if pid in disk else {}
        cached: Dict[str, Any] = {}
        if not refresh and cache_meta_path.exists():
            try:
                cached = json.loads(cache_meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cached = {}

        if (not cached or refresh) and spec and spec.get("repo"):
            try:
                ref = spec.get("ref") or self.github.resolve_ref(spec["repo"])
                fetched = self.github.fetch_sibling_docs(
                    repo=spec["repo"],
                    ref=ref,
                    file_path=spec.get("filePath") or "",
                    subpath=spec.get("subpath") or "",
                )
                cached = {
                    **fetched,
                    "fetchedAt": _utc_now(),
                }
                _atomic_write_json(cache_meta_path, cached)
            except Exception as exc:
                self.logs.warn(f"Could not fetch remote docs for '{pid}': {exc}")

        return {
            "id": pid,
            "name": local_insp.get("name") or (spec.get("name") if spec else pid),
            "repo": spec.get("repo", "") if spec else "",
            "ref": spec.get("ref", "") if spec else "",
            "filePath": spec.get("filePath", "") if spec else "",
            "readme": cached.get("readme") or "",
            "readmePath": cached.get("readmePath") or "",
            "configExample": cached.get("configExample") or "",
            "configExamplePath": cached.get("configExamplePath") or "",
            "docstring": local_insp.get("docstring") or "",
            "envVars": local_insp.get("envVars") or (spec.get("envVars") if spec else []) or [],
            "hooks": local_insp.get("hooks") or (spec.get("hooks") if spec else []) or [],
            "hasRoutes": bool(local_insp.get("hasRoutes") or (spec.get("hasRoutes") if spec else False)),
            "hasConfigBlock": self.nd_client.has_plugin_config_block(nd_cfg_path, pid),
        }

    # ------------------------------------------------------------------
    # Backups & Rollback
    # ------------------------------------------------------------------

    def _create_backup(self, plugin_id: str, reason: str = "update") -> Optional[Dict[str, Any]]:
        disk = self._scan_disk_plugins()
        info = disk.get(plugin_id)
        if not info:
            return None

        src = Path(info["path"])
        if not src.exists():
            return None

        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:19]
        insp = info["inspection"]
        ver = re.sub(r"[^a-zA-Z0-9._-]+", "", insp.get("version") or "unknown") or "unknown"
        backup_id = f"{ts}_{ver}"
        dest_dir = _ensure_within(self.config.backups_dir, self.config.backups_dir / plugin_id / backup_id)
        dest_dir.mkdir(parents=True, exist_ok=True)

        if src.is_file():
            shutil.copy2(src, dest_dir / src.name)
        else:
            shutil.copytree(src, dest_dir / src.name)

        rec = (self._state.get("installed") or {}).get(plugin_id) or {}
        meta = {
            "backupId": backup_id,
            "pluginId": plugin_id,
            "targetName": info["targetName"],
            "installMode": info["installMode"],
            "enabled": info["enabled"],
            "version": insp.get("version") or "",
            "sha256": insp.get("sha256") or "",
            "commitSha": rec.get("installedCommitSha") or "",
            "reason": reason,
            "createdAt": _utc_now(),
        }
        _atomic_write_json(dest_dir / "meta.json", meta)

        # Prune old backups beyond maxBackupsPerPlugin
        max_keep = int(self.config.get("maxBackupsPerPlugin") or 10)
        plugin_bdir = self.config.backups_dir / plugin_id
        dirs = sorted(
            [d for d in plugin_bdir.iterdir() if d.is_dir()],
            key=lambda d: d.name,
            reverse=True,
        )
        for old in dirs[max_keep:]:
            shutil.rmtree(old, ignore_errors=True)

        return meta

    def list_backups(self, plugin_id: str) -> List[Dict[str, Any]]:
        pid = _validate_id(plugin_id)
        plugin_bdir = _ensure_within(self.config.backups_dir, self.config.backups_dir / pid)
        if not plugin_bdir.exists():
            return []
        out: List[Dict[str, Any]] = []
        for entry in sorted(plugin_bdir.iterdir(), key=lambda p: p.name, reverse=True):
            if not entry.is_dir():
                continue
            meta_file = entry / "meta.json"
            if meta_file.exists():
                try:
                    out.append(json.loads(meta_file.read_text(encoding="utf-8")))
                    continue
                except (OSError, json.JSONDecodeError):
                    pass
            out.append({"backupId": entry.name, "pluginId": pid, "createdAt": ""})
        return out

    def rollback_plugin(self, plugin_id: str, backup_id: str) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        if "/" in backup_id or "\\" in backup_id or ".." in backup_id:
            raise ValueError("Invalid backup ID.")

        with self._op_lock:
            bdir = _ensure_within(self.config.backups_dir, self.config.backups_dir / pid / backup_id)
            meta_file = bdir / "meta.json"
            if not bdir.exists() or not meta_file.exists():
                raise FileNotFoundError(f"Backup '{backup_id}' not found for '{pid}'.")
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            target_name = _validate_target_name(meta["targetName"], meta.get("installMode", "file"))
            backup_item = bdir / target_name
            if not backup_item.exists():
                raise FileNotFoundError(f"Backup payload '{target_name}' missing.")

            # Validate before restoring
            if backup_item.is_file():
                insp = inspect_plugin_file(backup_item)
                if not insp.valid:
                    raise ValueError(f"Backup failed Python syntax validation: {insp.error}")

            # Save current version before overwriting
            self._create_backup(pid, reason="pre-rollback")

            # Restore to active or disabled directory matching current state (default enabled)
            disk = self._scan_disk_plugins()
            currently_enabled = disk[pid]["enabled"] if pid in disk else True
            dest_root = self.config.plugins_dir if currently_enabled else self.config.disabled_dir
            dest = _ensure_within(dest_root, dest_root / target_name)

            if backup_item.is_file():
                _atomic_write_text(dest, backup_item.read_text(encoding="utf-8"))
                restored_sha = compute_file_sha256(dest)
            else:
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(backup_item, dest)
                restored_sha = meta.get("sha256") or ""

            with self._lock:
                rec = self._state["installed"].get(pid)
                if rec is not None:
                    rec["installedVersion"] = meta.get("version") or ""
                    rec["installedCommitSha"] = meta.get("commitSha") or ""
                    rec["installedSha256"] = restored_sha
                    rec["updatedAt"] = _utc_now()
                    rec["updateAvailable"] = bool(
                        rec.get("remoteCommitSha")
                        and rec["remoteCommitSha"] != rec["installedCommitSha"]
                    )
                self._mark_restart_required(pid)
                self._save_state()

            self.logs.success(
                f"Rolled back '{pid}' to backup '{backup_id}' (v{meta.get('version') or 'unknown'})."
            )
            return {"ok": True, "pluginId": pid, "restoredBackup": meta}

    # ------------------------------------------------------------------
    # Install / Update / Uninstall / Enable / Disable
    # ------------------------------------------------------------------

    def install_or_update(
        self,
        plugin_id: str,
        force: bool = False,
        is_auto: bool = False,
    ) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        if not self._op_lock.acquire(blocking=False):
            raise RuntimeError("Another plugin installation or update is already in progress.")

        try:
            with self._lock:
                spec = self._find_plugin_spec(pid)
                disk = self._scan_disk_plugins()
                existing_rec = (self._state.get("installed") or {}).get(pid)

            if not spec or not spec.get("repo"):
                raise ValueError(f"Plugin '{pid}' not found in catalog or custom list.")

            repo = spec["repo"]
            ref = spec.get("ref") or self.github.resolve_ref(repo)
            file_path = spec.get("filePath") or ""
            subpath = spec.get("subpath") or ""
            install_mode = spec.get("installMode") or "file"
            target_name = _validate_target_name(spec["targetName"], install_mode)

            # Check local modification guard
            if pid in disk and existing_rec and existing_rec.get("installedSha256"):
                actual_sha = disk[pid]["inspection"].get("sha256", "")
                if actual_sha and actual_sha != existing_rec["installedSha256"] and not force:
                    raise ValueError(
                        f"Plugin '{pid}' was modified locally. Review the diff and confirm overwrite (force=true)."
                    )

            self.logs.info(f"Installing/updating '{spec['name']}' from {repo}@{ref}...")

            check_path = subpath if install_mode == "directory" else file_path
            commit = self.github.get_path_latest_commit(repo, check_path, ref=ref)
            commit_sha = commit["sha"] if commit else ""

            # Preserve current enabled/disabled status when updating; new installs start enabled
            keep_enabled = disk[pid]["enabled"] if pid in disk else True
            dest_root = self.config.plugins_dir if keep_enabled else self.config.disabled_dir
            dest_path = _ensure_within(dest_root, dest_root / target_name)

            installed_version = ""
            installed_sha256 = ""
            insp_name = spec["name"]
            insp_desc = spec.get("description") or ""

            if install_mode == "file":
                if not file_path:
                    raise ValueError(f"Plugin '{pid}' has no filePath defined.")
                source = self.github.fetch_raw_file(repo, commit_sha or ref, file_path)
                insp = inspect_plugin_source(source, filename=target_name)
                if not insp.valid:
                    raise ValueError(f"Python syntax validation failed: {insp.error}")
                if not insp.has_plugin_class and not force:
                    raise ValueError(
                        "File does not define a NoteDiscovery 'Plugin' class. "
                        "Use force=true to install anyway."
                    )

                if pid in disk:
                    self._create_backup(pid, reason="auto-update" if is_auto else "update")

                _atomic_write_text(dest_path, source)
                installed_version = insp.version
                installed_sha256 = insp.sha256
                insp_name = insp.name or insp_name
                insp_desc = insp.description or insp_desc
            else:
                files = self.github.fetch_directory_files(repo, commit_sha or ref, subpath)
                if not files:
                    raise ValueError(f"No files found in directory '{subpath}' of {repo}@{ref}.")
                # Validate all .py files in directory
                for rel_name, content in files.items():
                    if rel_name.endswith(".py"):
                        insp = inspect_plugin_source(content, filename=rel_name)
                        if not insp.valid:
                            raise ValueError(f"Syntax error in {rel_name}: {insp.error}")
                        if insp.has_plugin_class and not installed_version:
                            installed_version = insp.version
                            insp_name = insp.name or insp_name
                            insp_desc = insp.description or insp_desc

                if pid in disk:
                    self._create_backup(pid, reason="auto-update" if is_auto else "update")

                tmp_dir = dest_root / f".{target_name}.ndpm.tmp"
                if tmp_dir.exists():
                    shutil.rmtree(tmp_dir)
                tmp_dir.mkdir(parents=True, exist_ok=True)
                for rel_name, content in files.items():
                    out_file = _ensure_within(tmp_dir, tmp_dir / rel_name)
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    out_file.write_text(content, encoding="utf-8")
                if dest_path.exists():
                    shutil.rmtree(dest_path)
                os.replace(tmp_dir, dest_path)
                installed_sha256 = compute_sha256(
                    "\n".join(f"{k}:{v}" for k, v in sorted(files.items())).encode("utf-8")
                )

            # Refresh sibling docs cache in background/best-effort
            try:
                docs = self.github.fetch_sibling_docs(repo, commit_sha or ref, file_path, subpath)
                docs["fetchedAt"] = _utc_now()
                _atomic_write_json(self.config.cache_dir / pid / "docs.json", docs)
            except Exception:
                pass

            now = _utc_now()
            with self._lock:
                prev = (self._state.get("installed") or {}).get(pid) or {}
                self._state["installed"][pid] = {
                    "id": pid,
                    "name": insp_name,
                    "description": insp_desc,
                    "repo": repo,
                    "ref": ref,
                    "subpath": subpath,
                    "filePath": file_path,
                    "targetName": target_name,
                    "installMode": install_mode,
                    "origin": spec.get("origin") or prev.get("origin") or "custom",
                    "installedVersion": installed_version,
                    "installedCommitSha": commit_sha,
                    "installedSha256": installed_sha256,
                    "remoteVersion": installed_version,
                    "remoteCommitSha": commit_sha,
                    "remoteCommitMessage": commit["message"] if commit else "",
                    "remoteCommitDate": commit["date"] if commit else "",
                    "updateAvailable": False,
                    "autoUpdate": bool(prev.get("autoUpdate", False)),
                    "installedAt": prev.get("installedAt") or now,
                    "updatedAt": now,
                }
                self._mark_restart_required(pid)
                self._save_state()

            ver_label = f"v{installed_version}" if installed_version else (commit_sha[:7] or "installed")
            self.logs.success(f"Installed '{insp_name}' ({ver_label}) into {dest_path.name}.")

            event = "auto_update" if is_auto else "install_succeeded"
            self._notify(
                event=event,
                title=f"Plugin {'auto-updated' if is_auto else 'installed'}: {insp_name}",
                message=f"{insp_name} ({ver_label}) is ready in NoteDiscovery plugins/.",
                details={"pluginId": pid, "version": installed_version, "commit": commit_sha[:7]},
            )

            restarted = False
            if self.config.get("autoRestartAfterUpdate") and self._docker_client().is_available()["enabled"]:
                try:
                    self.restart_notediscovery()
                    restarted = True
                except Exception as exc:
                    self.logs.warn(f"Auto-restart NoteDiscovery failed: {exc}")

            return {
                "ok": True,
                "pluginId": pid,
                "name": insp_name,
                "version": installed_version,
                "commitSha": commit_sha,
                "restarted": restarted,
            }

        except Exception as exc:
            self.logs.error(f"Install/update failed for '{pid}': {exc}")
            self._notify(
                event="install_failed",
                title=f"Plugin install failed: {pid}",
                message=str(exc),
                details={"pluginId": pid},
            )
            raise
        finally:
            self._op_lock.release()

    def install_all_updates(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            pending = [
                pid
                for pid, rec in (self._state.get("installed") or {}).items()
                if rec.get("updateAvailable")
            ]
        if not pending:
            self.logs.info("All managed plugins are already up to date.")
            return {"updated": [], "failed": []}

        self.logs.info(f"Updating {len(pending)} plugin(s)...")
        updated: List[str] = []
        failed: List[Dict[str, str]] = []
        for pid in pending:
            try:
                self.install_or_update(pid, force=force)
                updated.append(pid)
            except Exception as exc:
                failed.append({"id": pid, "error": str(exc)})
        return {"updated": updated, "failed": failed}

    def uninstall_plugin(self, plugin_id: str) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        with self._op_lock:
            disk = self._scan_disk_plugins()
            info = disk.get(pid)
            if info:
                self._create_backup(pid, reason="uninstall")
                target = Path(info["path"])
                if target.is_file():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)

            with self._lock:
                existed = pid in (self._state.get("installed") or {})
                self._state.get("installed", {}).pop(pid, None)
                if info or existed:
                    self._mark_restart_required(pid)
                self._save_state()

            if not info and not existed:
                raise FileNotFoundError(f"Plugin '{pid}' is not installed.")

            self.logs.success(f"Uninstalled '{pid}' (backup preserved in /data/backups/{pid}).")
            return {"ok": True, "uninstalled": pid}

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        with self._op_lock:
            disk = self._scan_disk_plugins()
            info = disk.get(pid)
            if not info:
                raise FileNotFoundError(f"Plugin '{pid}' not found on disk.")
            if info["enabled"] == enabled:
                return {"ok": True, "pluginId": pid, "enabled": enabled, "changed": False}

            src = Path(info["path"])
            dest_root = self.config.plugins_dir if enabled else self.config.disabled_dir
            dest = _ensure_within(dest_root, dest_root / info["targetName"])
            dest_root.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                if dest.is_dir():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
            shutil.move(str(src), str(dest))

            with self._lock:
                self._mark_restart_required(pid)
                self._save_state()

            action = "Enabled" if enabled else "Disabled"
            self.logs.success(f"{action} plugin '{pid}'.")
            return {"ok": True, "pluginId": pid, "enabled": enabled, "changed": True}

    def set_plugin_auto_update(self, plugin_id: str, auto_update: bool) -> Dict[str, Any]:
        pid = _validate_id(plugin_id)
        with self._lock:
            rec = (self._state.get("installed") or {}).get(pid)
            if not rec:
                raise KeyError(f"Plugin '{pid}' is not a managed plugin.")
            rec["autoUpdate"] = bool(auto_update)
            self._save_state()
        self.logs.info(f"Auto-update for '{pid}' set to {'on' if auto_update else 'off'}.")
        return {"ok": True, "pluginId": pid, "autoUpdate": bool(auto_update)}

    def link_unmanaged_plugin(self, plugin_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Attach a GitHub repository/filePath to an existing manually installed local plugin."""
        pid = _validate_id(plugin_id)
        disk = self._scan_disk_plugins()
        if pid not in disk:
            raise FileNotFoundError(f"Local plugin '{pid}' not found on disk.")

        raw_repo = str(payload.get("repo") or "").strip()
        if not raw_repo:
            raise ValueError("Missing 'repo' field.")
        parsed = parse_repo_input(raw_repo)
        repo = parsed["repo"]
        ref = str(payload.get("ref") or "").strip() or parsed["ref"] or self.github.resolve_ref(repo)
        file_path = sanitize_rel_path(str(payload.get("filePath") or "")) or parsed["filePath"]
        subpath = sanitize_rel_path(str(payload.get("subpath") or "")) or parsed["subpath"]

        if not file_path:
            # Try matching filename inside repo
            scanned = self.github.scan_repo_plugins(repo, ref=ref, subpath=subpath)
            matches = [p for p in scanned["plugins"] if p["targetName"] == disk[pid]["targetName"]]
            if len(matches) == 1:
                file_path = matches[0]["filePath"]
                subpath = matches[0]["subpath"]
            elif len(scanned["plugins"]) == 1:
                file_path = scanned["plugins"][0]["filePath"]
                subpath = scanned["plugins"][0]["subpath"]
            else:
                raise ValueError("Specify exact 'filePath' in repository to link this plugin.")

        insp = disk[pid]["inspection"]
        with self._lock:
            self._state["installed"][pid] = {
                "id": pid,
                "name": insp.get("name") or pid,
                "description": insp.get("description") or "",
                "repo": repo,
                "ref": ref,
                "subpath": subpath,
                "filePath": file_path,
                "targetName": disk[pid]["targetName"],
                "installMode": disk[pid]["installMode"],
                "origin": "custom",
                "installedVersion": insp.get("version") or "",
                "installedCommitSha": "",
                "installedSha256": insp.get("sha256") or "",
                "remoteVersion": "",
                "remoteCommitSha": "",
                "updateAvailable": False,
                "autoUpdate": False,
                "installedAt": disk[pid]["modifiedAt"],
                "updatedAt": _utc_now(),
            }
            self._save_state()

        self.logs.success(f"Linked local plugin '{pid}' to {repo} ({file_path}).")
        return {"ok": True, "pluginId": pid, "repo": repo, "filePath": file_path}

    # ------------------------------------------------------------------
    # NoteDiscovery Restart & Backup Export/Import
    # ------------------------------------------------------------------

    def restart_notediscovery(self) -> Dict[str, Any]:
        client = self._docker_client()
        self.logs.info(f"Restarting NoteDiscovery container '{client.container_name}'...")
        res = client.restart_container()
        with self._lock:
            self._state["restartRequired"] = False
            self._state["pendingRestartPlugins"] = []
            self._save_state()
        self.logs.success(f"NoteDiscovery container '{client.container_name}' restarted.")
        return res

    def acknowledge_restart(self) -> Dict[str, Any]:
        """Let the user clear the restart-required banner after a manual restart."""
        with self._lock:
            self._state["restartRequired"] = False
            self._state["pendingRestartPlugins"] = []
            self._save_state()
        self.logs.info("Restart-required status cleared.")
        return {"ok": True}

    def export_manager_backup(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "schemaVersion": 1,
                "exportedAt": _utc_now(),
                "custom": self._custom_data,
                "installed": self._state.get("installed") or {},
            }

    def import_manager_backup(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict) or "custom" not in payload:
            raise ValueError("Invalid backup JSON format.")
        custom = payload.get("custom") or {}
        if not isinstance(custom, dict):
            raise ValueError("Invalid 'custom' section in backup.")

        with self._lock:
            self._custom_data = {
                "schemaVersion": 1,
                "sources": list(custom.get("sources") or []),
                "plugins": list(custom.get("plugins") or []),
            }
            self._save_custom()
            imported_installed = payload.get("installed") or {}
            restored_links = 0
            disk = self._scan_disk_plugins()
            if isinstance(imported_installed, dict):
                for pid, rec in imported_installed.items():
                    if pid in disk and isinstance(rec, dict):
                        self._state["installed"][pid] = rec
                        restored_links += 1
            self._save_state()

        self.logs.success(
            f"Imported backup: {len(self._custom_data['plugins'])} custom plugin(s), "
            f"{len(self._custom_data['sources'])} custom source(s), {restored_links} linked plugin(s)."
        )
        return {
            "ok": True,
            "customPlugins": len(self._custom_data["plugins"]),
            "customSources": len(self._custom_data["sources"]),
            "restoredLinks": restored_links,
        }
