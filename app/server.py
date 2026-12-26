"""Lightweight multi-threaded HTTP API, SSE log streamer, and single-file Web UI server."""

from __future__ import annotations

import hmac
import json
import queue
import re
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import __version__
from .config import AppConfig
from .github_client import GitHubError
from .i18n import I18nStore
from .log_bus import LogBus
from .manager import PluginManager


WEBUI_PATH = Path(__file__).resolve().parent / "webui.html"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
STATIC_ASSETS = {
    "/icon.png": ("icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon.ico": ("favicon.png", "image/png"),
    "/apple-touch-icon.png": ("icon-192.png", "image/png"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
}
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB


class PluginManagerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        config: AppConfig,
        manager: PluginManager,
        logs: LogBus,
        i18n: I18nStore,
        on_settings_updated: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config
        self.manager = manager
        self.logs = logs
        self.i18n = i18n
        self.on_settings_updated = on_settings_updated
        super().__init__(server_address, PluginManagerHandler)


class PluginManagerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: PluginManagerHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout clean; meaningful events go through LogBus
        return

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        has_cache_header = bool(extra_headers and any(k.lower() == "cache-control" for k in extra_headers))
        if not has_cache_header:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _read_json_body(self) -> Dict[str, Any]:
        length_str = self.headers.get("Content-Length", "0")
        try:
            length = int(length_str)
        except ValueError:
            raise ValueError("Invalid Content-Length header.")
        if length > MAX_BODY_BYTES:
            raise ValueError("Request body exceeds maximum allowed size.")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object.")
        return data

    def _is_authorized(self, query: Dict[str, list]) -> bool:
        expected = self.server.config.auth_token
        if not expected:
            return True
        auth_header = (self.headers.get("Authorization") or "").strip()
        provided = ""
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
        elif "token" in query and query["token"]:
            provided = query["token"][0].strip()
        return bool(provided) and hmac.compare_digest(provided, expected)

    def _require_auth(self, query: Dict[str, list]) -> bool:
        if self._is_authorized(query):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized. Provide a valid access token."})
        return False

    def _handle_exception(self, exc: Exception) -> None:
        if isinstance(exc, (ValueError, json.JSONDecodeError)):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        elif isinstance(exc, (KeyError, FileNotFoundError)):
            msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
            self._send_json(HTTPStatus.NOT_FOUND, {"error": msg})
        elif isinstance(exc, PermissionError):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        elif isinstance(exc, GitHubError):
            status = exc.status if 400 <= exc.status < 600 else HTTPStatus.BAD_GATEWAY
            self._send_json(status, {"error": str(exc)})
        elif isinstance(exc, RuntimeError):
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        else:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    # ------------------------------------------------------------------
    # SSE Streaming for /api/logs
    # ------------------------------------------------------------------

    def _stream_logs_sse(self, since_id: int) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub = self.server.logs.subscribe()
        try:
            # Send backlog first
            for entry in self.server.logs.since(since_id):
                chunk = f"id: {entry['id']}\ndata: {json.dumps(entry, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()

            while True:
                try:
                    entry = sub.get(timeout=15.0)
                    chunk = f"id: {entry['id']}\ndata: {json.dumps(entry, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    # Keep-alive comment
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.logs.unsubscribe(sub)

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                html = WEBUI_PATH.read_bytes()
                self._send_bytes(HTTPStatus.OK, html, "text/html; charset=utf-8")
                return

            if path in STATIC_ASSETS:
                asset_name, content_type = STATIC_ASSETS[path]
                asset_path = ASSETS_DIR / asset_name
                if asset_path.exists():
                    self._send_bytes(
                        HTTPStatus.OK,
                        asset_path.read_bytes(),
                        content_type,
                        extra_headers={"Cache-Control": "public, max-age=86400"},
                    )
                    return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__})
                return

            if path == "/api/auth/status":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "authEnabled": bool(self.server.config.auth_token),
                        "authorized": self._is_authorized(query),
                    },
                )
                return

            if path == "/api/i18n":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "languages": self.server.i18n.available_languages(),
                        "defaultLanguage": self.server.config.get("defaultLanguage") or "nl",
                    },
                )
                return

            m = re.match(r"^/api/i18n/([A-Za-z0-9_-]+)$", path)
            if m:
                lang = m.group(1)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "lang": lang,
                        "languages": self.server.i18n.available_languages(),
                        "messages": self.server.i18n.get_dictionary(lang),
                    },
                )
                return

            # All other API endpoints require auth if AUTH_TOKEN is set
            if not self._require_auth(query):
                return

            if path == "/api/overview":
                probe_live = query.get("live", ["0"])[0] in ("1", "true", "yes")
                self._send_json(HTTPStatus.OK, self.server.manager.list_overview(probe_live=probe_live))
                return

            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, self.server.config.public_dict())
                return

            if path == "/api/notediscovery/config":
                cfg = self.server.manager.nd_client.read_config_yaml(
                    str(self.server.config.get("notediscoveryConfig") or "")
                )
                self._send_json(HTTPStatus.OK, cfg)
                return

            if path == "/api/backup/export":
                data = self.server.manager.export_manager_backup()
                raw = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    raw,
                    "application/json; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": 'attachment; filename="notediscovery-plugin-manager-backup.json"'
                    },
                )
                return

            if path == "/api/logs":
                since_raw = query.get("since", ["0"])[0]
                try:
                    since_id = int(since_raw)
                except ValueError:
                    since_id = 0
                accept = (self.headers.get("Accept") or "").lower()
                wants_stream = "text/event-stream" in accept or query.get("stream", ["0"])[0] in ("1", "true")
                if wants_stream:
                    self._stream_logs_sse(since_id)
                else:
                    self._send_json(HTTPStatus.OK, {"logs": self.server.logs.since(since_id)})
                return

            m = re.match(r"^/api/plugins/([^/]+)/diff$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.get_plugin_diff(pid))
                return

            m = re.match(r"^/api/plugins/([^/]+)/docs$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json(HTTPStatus.OK, self.server.manager.get_plugin_docs(pid, refresh=refresh))
                return

            m = re.match(r"^/api/plugins/([^/]+)/backups$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, {"backups": self.server.manager.list_backups(pid)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Endpoint not found: {path}"})
        except Exception as exc:
            self._handle_exception(exc)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if not self._require_auth(query):
            return

        try:
            body = self._read_json_body()

            if path == "/api/scan":
                res = self.server.manager.scan_repository(
                    raw_input=str(body.get("repo") or ""),
                    ref=str(body.get("ref") or ""),
                    subpath=str(body.get("subpath") or ""),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/catalog/refresh":
                self._send_json(HTTPStatus.OK, self.server.manager.refresh_catalog())
                return

            if path == "/api/check":
                res = self.server.manager.check_updates(
                    refresh_catalog=bool(body.get("refreshCatalog", False))
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/plugins/custom":
                self._send_json(HTTPStatus.OK, self.server.manager.add_custom_plugin(body))
                return

            if path == "/api/sources":
                self._send_json(HTTPStatus.OK, self.server.manager.add_custom_source(body))
                return

            if path == "/api/plugins/update-all":
                self._send_json(
                    HTTPStatus.OK,
                    self.server.manager.install_all_updates(force=bool(body.get("force", False))),
                )
                return

            if path == "/api/notediscovery/restart":
                self._send_json(HTTPStatus.OK, self.server.manager.restart_notediscovery())
                return

            if path == "/api/notediscovery/ack-restart":
                self._send_json(HTTPStatus.OK, self.server.manager.acknowledge_restart())
                return

            if path == "/api/webhook/test":
                url = str(body.get("webhookUrl") or self.server.config.get("webhookUrl") or "")
                res = self.server.manager.notifier.send(
                    webhook_url=url,
                    event="test",
                    title="NoteDiscovery Plugin Manager — Test",
                    message="Webhook connection works!",
                    force=True,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/backup/import":
                self._send_json(HTTPStatus.OK, self.server.manager.import_manager_backup(body))
                return

            m = re.match(r"^/api/plugins/([^/]+)/install$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                res = self.server.manager.install_or_update(pid, force=bool(body.get("force", False)))
                self._send_json(HTTPStatus.OK, res)
                return

            m = re.match(r"^/api/plugins/([^/]+)/enable$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.set_plugin_enabled(pid, True))
                return

            m = re.match(r"^/api/plugins/([^/]+)/disable$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.set_plugin_enabled(pid, False))
                return

            m = re.match(r"^/api/plugins/([^/]+)/auto-update$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(
                    HTTPStatus.OK,
                    self.server.manager.set_plugin_auto_update(pid, bool(body.get("enabled", False))),
                )
                return

            m = re.match(r"^/api/plugins/([^/]+)/link$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.link_unmanaged_plugin(pid, body))
                return

            m = re.match(r"^/api/plugins/([^/]+)/rollback$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                backup_id = str(body.get("backupId") or "").strip()
                if not backup_id:
                    raise ValueError("Missing 'backupId'.")
                self._send_json(HTTPStatus.OK, self.server.manager.rollback_plugin(pid, backup_id))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Endpoint not found: {path}"})
        except Exception as exc:
            self._handle_exception(exc)

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if not self._require_auth(query):
            return

        try:
            body = self._read_json_body()

            if path == "/api/settings":
                updated = self.server.config.update(body)
                if self.server.on_settings_updated:
                    self.server.on_settings_updated()
                self.server.logs.info("Settings updated.")
                self._send_json(HTTPStatus.OK, updated)
                return

            if path == "/api/notediscovery/config":
                content = body.get("content")
                if not isinstance(content, str):
                    raise ValueError("Missing 'content' string.")
                res = self.server.manager.nd_client.write_config_yaml(
                    str(self.server.config.get("notediscoveryConfig") or ""),
                    content,
                    self.server.config.backups_dir,
                )
                self.server.logs.success("Saved NoteDiscovery config.yaml (backup created).")
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Endpoint not found: {path}"})
        except Exception as exc:
            self._handle_exception(exc)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if not self._require_auth(query):
            return

        try:
            m = re.match(r"^/api/plugins/custom/([^/]+)$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.remove_custom_plugin(pid))
                return

            m = re.match(r"^/api/sources/([^/]+)$", path)
            if m:
                sid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.remove_custom_source(sid))
                return

            m = re.match(r"^/api/plugins/([^/]+)$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(HTTPStatus.OK, self.server.manager.uninstall_plugin(pid))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Endpoint not found: {path}"})
        except Exception as exc:
            self._handle_exception(exc)
