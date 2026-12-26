"""Optional live integration with NoteDiscovery HTTP API and mounted config.yaml."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


class NoteDiscoveryClient:
    """Probes NoteDiscovery health, plugin status endpoints, and optional config.yaml."""

    def __init__(self, timeout: float = 3.0) -> None:
        self.timeout = timeout

    def check_health(self, base_url: str) -> Dict[str, Any]:
        url = (base_url or "").strip().rstrip("/")
        if not url:
            return {"configured": False, "online": False, "url": ""}

        # NoteDiscovery serves web UI at / and often /health or /api/health
        for path in ("/health", "/api/health", "/"):
            req = urllib.request.Request(
                f"{url}{path}",
                headers={"User-Agent": "NoteDiscovery-Plugin-Manager/1.0"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if 200 <= resp.status < 500:
                        return {
                            "configured": True,
                            "online": True,
                            "url": url,
                            "statusCode": resp.status,
                            "endpoint": path,
                        }
            except urllib.error.HTTPError as exc:
                # 401/403 still means NoteDiscovery is reachable and running
                if exc.code in (401, 403):
                    return {
                        "configured": True,
                        "online": True,
                        "url": url,
                        "statusCode": exc.code,
                        "endpoint": path,
                    }
            except Exception:
                continue

        return {
            "configured": True,
            "online": False,
            "url": url,
            "error": "NoteDiscovery did not respond",
        }

    def probe_plugin_status(self, base_url: str, plugin_id: str) -> Optional[Dict[str, Any]]:
        """Query optional /api/plugins/<plugin_id>/status endpoint if exposed by the plugin."""
        url = (base_url or "").strip().rstrip("/")
        if not url or not plugin_id:
            return None
        endpoint = f"{url}/api/plugins/{plugin_id}/status"
        req = urllib.request.Request(
            endpoint,
            headers={
                "Accept": "application/json",
                "User-Agent": "NoteDiscovery-Plugin-Manager/1.0",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if isinstance(data, dict):
                        return {"reachable": True, "endpoint": endpoint, "data": data}
        except Exception:
            return None
        return None

    @staticmethod
    def config_status(config_path_str: str) -> Dict[str, Any]:
        raw = (config_path_str or "").strip()
        if not raw:
            return {"configured": False, "exists": False, "path": "", "writable": False}
        p = Path(raw)
        exists = p.exists() and p.is_file()
        writable = os.access(p if exists else p.parent, os.W_OK) if (exists or p.parent.exists()) else False
        return {
            "configured": True,
            "exists": exists,
            "path": str(p),
            "writable": writable,
        }

    @staticmethod
    def read_config_yaml(config_path_str: str) -> Dict[str, Any]:
        info = NoteDiscoveryClient.config_status(config_path_str)
        if not info["configured"]:
            raise RuntimeError("NOTEDISCOVERY_CONFIG is not configured.")
        if not info["exists"]:
            raise FileNotFoundError(f"Config file not found: {info['path']}")
        content = Path(info["path"]).read_text(encoding="utf-8")
        return {**info, "content": content}

    @staticmethod
    def write_config_yaml(config_path_str: str, content: str, backup_dir: Path) -> Dict[str, Any]:
        info = NoteDiscoveryClient.config_status(config_path_str)
        if not info["configured"]:
            raise RuntimeError("NOTEDISCOVERY_CONFIG is not configured.")
        target = Path(info["path"])
        if not info["writable"]:
            raise PermissionError(f"Config file is not writable: {target}")

        # Always save a timestamped backup before overwriting config.yaml
        if target.exists():
            cfg_backups = backup_dir / "_notediscovery_config"
            cfg_backups.mkdir(parents=True, exist_ok=True)
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            (cfg_backups / f"config_{ts}.yaml").write_text(
                target.read_text(encoding="utf-8"),
                encoding="utf-8",
            )

        tmp = target.with_suffix(target.suffix + ".ndpm.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
        return NoteDiscoveryClient.config_status(config_path_str)

    @staticmethod
    def has_plugin_config_block(config_path_str: str, plugin_id: str) -> Optional[bool]:
        """Lightweight YAML check for whether plugins.<plugin_id>: exists in config.yaml."""
        info = NoteDiscoveryClient.config_status(config_path_str)
        if not info["exists"]:
            return None
        try:
            text = Path(info["path"]).read_text(encoding="utf-8")
        except OSError:
            return None
        # Look for top-level `plugins:` followed by indented `<plugin_id>:`
        in_plugins = False
        pattern = re.compile(rf"^\s+{re.escape(plugin_id)}\s*:")
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not line[0].isspace():
                in_plugins = stripped.startswith("plugins:")
                continue
            if in_plugins and pattern.match(line):
                return True
        return False
