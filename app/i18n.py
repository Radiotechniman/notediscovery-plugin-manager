"""Auto-discovering i18n loader reading locales/*.json with automatic 'en' fallback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from .config import LOCALES_DIR


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


class I18nStore:
    """Loads locale dictionaries from locales/*.json."""

    def __init__(self, locales_dir: Path = LOCALES_DIR) -> None:
        self.locales_dir = locales_dir

    def available_languages(self) -> List[str]:
        if not self.locales_dir.exists():
            return ["en"]
        langs = sorted(p.stem.lower() for p in self.locales_dir.glob("*.json"))
        return langs or ["en"]

    def _read_locale(self, lang: str) -> Dict[str, Any]:
        safe = "".join(ch for ch in lang.lower() if ch.isalnum() or ch in ("-", "_"))
        path = self.locales_dir / f"{safe}.json"
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get_dictionary(self, lang: str) -> Dict[str, Any]:
        base = self._read_locale("en")
        target_lang = (lang or "en").strip().lower()
        if target_lang == "en":
            return base
        override = self._read_locale(target_lang)
        return _deep_merge(base, override)
