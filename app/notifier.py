"""Webhook notification dispatcher (Discord, ntfy, Gotify, Homey, generic JSON)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


class WebhookNotifier:
    """Sends lightweight webhook notifications without external dependencies."""

    def __init__(self, timeout: float = 8.0) -> None:
        self.timeout = timeout

    def send(
        self,
        webhook_url: str,
        event: str,
        title: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        allowed_events: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        url = (webhook_url or "").strip()
        if not url:
            return {"sent": False, "reason": "No webhook URL configured"}

        if not force and allowed_events is not None and event not in allowed_events:
            return {"sent": False, "reason": f"Event '{event}' disabled"}

        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()

        headers = {"User-Agent": "NoteDiscovery-Plugin-Manager/1.0"}
        method = "POST"
        payload_bytes: bytes

        if "discord.com" in host or "discordapp.com" in host:
            # Discord webhook format
            headers["Content-Type"] = "application/json"
            payload_bytes = json.dumps(
                {
                    "username": "NoteDiscovery Plugin Manager",
                    "content": f"**{title}**\n{message}",
                }
            ).encode("utf-8")
        elif "gotify" in host or path.endswith("/message"):
            # Gotify format
            headers["Content-Type"] = "application/json"
            payload_bytes = json.dumps(
                {"title": title, "message": message, "priority": 5}
            ).encode("utf-8")
        elif "ntfy.sh" in host or "ntfy." in host:
            # ntfy plain-text format with Title header
            headers["Title"] = title
            headers["Tags"] = "package"
            headers["Content-Type"] = "text/plain; charset=utf-8"
            payload_bytes = message.encode("utf-8")
        elif "webhook.homey.app" in host:
            # Homey Logic webhook (supports GET/POST with ?tag=... or JSON body)
            sep = "&" if "?" in url else "?"
            tag_val = urllib.parse.quote(f"{title}: {message}")
            url = f"{url}{sep}tag={tag_val}"
            headers["Content-Type"] = "application/json"
            payload_bytes = json.dumps(
                {
                    "event": event,
                    "title": title,
                    "message": message,
                    "details": details or {},
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ).encode("utf-8")
        else:
            # Generic JSON webhook
            headers["Content-Type"] = "application/json"
            payload_bytes = json.dumps(
                {
                    "source": "notediscovery-plugin-manager",
                    "event": event,
                    "title": title,
                    "message": message,
                    "details": details or {},
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ).encode("utf-8")

        req = urllib.request.Request(url, data=payload_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return {"sent": True, "status": resp.status}
        except urllib.error.HTTPError as exc:
            return {"sent": False, "status": exc.code, "error": f"HTTP {exc.code}: {exc.reason}"}
        except Exception as exc:
            return {"sent": False, "error": str(exc)}
