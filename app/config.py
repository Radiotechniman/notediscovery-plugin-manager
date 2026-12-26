"""Configuration management for NoteDiscovery Plugin Manager."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List


ROOT_DIR = Path(__file__).resolve().parent.parent
LOCALES_DIR = ROOT_DIR / "locales"
BUNDLED_CATALOG_PATH = ROOT_DIR / "default_plugins.json"

DEFAULT_WEBHOOK_EVENTS = [
    "update_available",
    "install_succeeded",
    "install_failed",
    "auto_update",
]


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_list(name: str, default: List[str]) -> List[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


class AppConfig:
    """Holds runtime configuration from environment variables + persisted settings.json."""

    EDITABLE_KEYS = {
        "defaultLanguage",
        "githubToken",
        "defaultCatalogUrl",
        "checkIntervalMinutes",
        "maxBackupsPerPlugin",
        "notediscoveryUrl",
        "notediscoveryConfig",
        "notediscoveryContainer",
        "dockerHost",
        "webhookUrl",
        "webhookEvents",
        "autoRestartAfterUpdate",
    }

    SECRET_KEYS = {"authToken", "githubToken", "webhookUrl"}

    def __init__(self, data_dir: Path | None = None, plugins_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.host: str = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
        self.port: int = _env_int("PORT", 8088)
        self.data_dir: Path = (
            Path(data_dir)
            if data_dir is not None
            else Path(os.environ.get("DATA_DIR", str(ROOT_DIR / "data")))
        ).resolve()
        self.plugins_dir: Path = (
            Path(plugins_dir)
            if plugins_dir is not None
            else Path(os.environ.get("PLUGINS_DIR", str(ROOT_DIR / "plugins")))
        ).resolve()

        self.auth_token: str = os.environ.get("AUTH_TOKEN", "").strip()

        self._env_defaults: Dict[str, Any] = {
            "defaultLanguage": os.environ.get("DEFAULT_LANGUAGE", "nl").strip().lower() or "nl",
            "githubToken": os.environ.get("GITHUB_TOKEN", "").strip(),
            "defaultCatalogUrl": os.environ.get("DEFAULT_CATALOG_URL", "").strip(),
            "checkIntervalMinutes": max(0, _env_int("CHECK_INTERVAL_MINUTES", 60)),
            "maxBackupsPerPlugin": max(1, _env_int("MAX_BACKUPS_PER_PLUGIN", 10)),
            "notediscoveryUrl": os.environ.get("NOTEDISCOVERY_URL", "").strip().rstrip("/"),
            "notediscoveryConfig": os.environ.get("NOTEDISCOVERY_CONFIG", "").strip(),
            "notediscoveryContainer": os.environ.get("NOTEDISCOVERY_CONTAINER", "").strip(),
            "dockerHost": os.environ.get("DOCKER_HOST", "").strip(),
            "webhookUrl": os.environ.get("WEBHOOK_URL", "").strip(),
            "webhookEvents": _env_list("WEBHOOK_EVENTS", DEFAULT_WEBHOOK_EVENTS),
            "autoRestartAfterUpdate": _env_bool("AUTO_RESTART_AFTER_UPDATE", False),
        }

        self._overrides: Dict[str, Any] = {}
        self.ensure_directories()
        self._load_overrides()

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "settings.json"

    @property
    def disabled_dir(self) -> Path:
        return self.data_dir / "disabled"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.disabled_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _load_overrides(self) -> None:
        with self._lock:
            if not self.settings_path.exists():
                return
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._overrides = {
                        k: v for k, v in raw.items() if k in self.EDITABLE_KEYS
                    }
            except (OSError, json.JSONDecodeError):
                self._overrides = {}

    def _save_overrides(self) -> None:
        tmp = self.settings_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._overrides, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.settings_path)

    def get(self, key: str) -> Any:
        with self._lock:
            if key in self._overrides:
                return self._overrides[key]
            return self._env_defaults.get(key)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Update editable runtime settings and persist them to settings.json."""
        with self._lock:
            for key, value in patch.items():
                if key not in self.EDITABLE_KEYS:
                    continue
                if key in ("githubToken", "webhookUrl") and value == "__KEEP__":
                    continue
                if key == "checkIntervalMinutes":
                    try:
                        value = max(0, int(value))
                    except (TypeError, ValueError):
                        continue
                elif key == "maxBackupsPerPlugin":
                    try:
                        value = max(1, min(100, int(value)))
                    except (TypeError, ValueError):
                        continue
                elif key == "autoRestartAfterUpdate":
                    value = bool(value)
                elif key == "webhookEvents":
                    if isinstance(value, str):
                        value = [x.strip() for x in value.split(",") if x.strip()]
                    elif isinstance(value, list):
                        value = [str(x).strip() for x in value if str(x).strip()]
                    else:
                        continue
                elif key == "notediscoveryUrl":
                    value = str(value or "").strip().rstrip("/")
                else:
                    value = str(value or "").strip()
                self._overrides[key] = value
            self._save_overrides()
            return self.public_dict()

    def public_dict(self) -> Dict[str, Any]:
        """Return settings safe to display in the UI (never leaking raw tokens)."""
        with self._lock:
            github_token = str(self.get("githubToken") or "")
            webhook_url = str(self.get("webhookUrl") or "")
            return {
                "defaultLanguage": self.get("defaultLanguage"),
                "hasGithubToken": bool(github_token),
                "githubTokenPreview": (
                    f"{github_token[:4]}…{github_token[-4:]}"
                    if len(github_token) > 10
                    else ("••••" if github_token else "")
                ),
                "defaultCatalogUrl": self.get("defaultCatalogUrl"),
                "checkIntervalMinutes": self.get("checkIntervalMinutes"),
                "maxBackupsPerPlugin": self.get("maxBackupsPerPlugin"),
                "notediscoveryUrl": self.get("notediscoveryUrl"),
                "notediscoveryConfig": self.get("notediscoveryConfig"),
                "notediscoveryContainer": self.get("notediscoveryContainer"),
                "dockerHost": self.get("dockerHost"),
                "hasWebhookUrl": bool(webhook_url),
                "webhookHost": self._mask_webhook(webhook_url),
                "webhookEvents": list(self.get("webhookEvents") or []),
                "autoRestartAfterUpdate": bool(self.get("autoRestartAfterUpdate")),
                "authEnabled": bool(self.auth_token),
                "dataDir": str(self.data_dir),
                "pluginsDir": str(self.plugins_dir),
            }

    @staticmethod
    def _mask_webhook(url: str) -> str:
        if not url:
            return ""
        # Keep scheme + host visible, hide path/query secrets
        parts = url.split("://", 1)
        if len(parts) == 2:
            scheme, rest = parts
            host = rest.split("/", 1)[0]
            return f"{scheme}://{host}/•••"
        return "•••"
