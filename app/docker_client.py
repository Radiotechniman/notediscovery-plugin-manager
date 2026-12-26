"""Opt-in Docker Engine API client for restarting NoteDiscovery without extra dependencies."""

from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


DEFAULT_SOCKET_PATH = "/var/run/docker.sock"


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection subclass communicating over a Unix domain socket."""

    def __init__(self, socket_path: str, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class DockerRestartClient:
    """Minimal Docker API client supporting Unix socket or TCP/HTTP docker-socket-proxy."""

    def __init__(self, container_name: str = "", docker_host: str = "") -> None:
        self.container_name = container_name.strip()
        self.docker_host = docker_host.strip()

    def _resolve_transport(self) -> Tuple[str, str]:
        """Return ('unix', path) or ('http', 'host:port') or ('none', reason)."""
        if self.docker_host:
            host = self.docker_host
            if host.startswith("unix://"):
                path = host[len("unix://"):]
                if Path(path).exists():
                    return ("unix", path)
                return ("none", f"Unix socket not found: {path}")
            if host.startswith("tcp://"):
                host = "http://" + host[len("tcp://"):]
            if host.startswith("http://") or host.startswith("https://"):
                return ("http", host)
            return ("http", "http://" + host)

        if Path(DEFAULT_SOCKET_PATH).exists() and os.access(DEFAULT_SOCKET_PATH, os.R_OK | os.W_OK):
            return ("unix", DEFAULT_SOCKET_PATH)
        return ("none", "Docker socket not mounted and DOCKER_HOST not configured")

    def is_available(self) -> Dict[str, Any]:
        if not self.container_name:
            return {
                "enabled": False,
                "container": "",
                "transport": "none",
                "reason": "NOTEDISCOVERY_CONTAINER not configured",
            }
        mode, target = self._resolve_transport()
        return {
            "enabled": mode != "none",
            "container": self.container_name,
            "transport": mode,
            "reason": "" if mode != "none" else target,
        }

    def _request(
        self,
        method: str,
        path: str,
        timeout: float = 15.0,
    ) -> Tuple[int, str]:
        mode, target = self._resolve_transport()
        if mode == "none":
            raise RuntimeError(target)

        conn: http.client.HTTPConnection
        if mode == "unix":
            conn = _UnixHTTPConnection(target, timeout=timeout)
        else:
            parsed = urllib.parse.urlparse(target)
            hostname = parsed.hostname or "localhost"
            port = parsed.port or (443 if parsed.scheme == "https" else 2375)
            if parsed.scheme == "https":
                conn = http.client.HTTPSConnection(hostname, port, timeout=timeout)
            else:
                conn = http.client.HTTPConnection(hostname, port, timeout=timeout)

        try:
            conn.request(method, path, headers={"Host": "localhost", "Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, body
        finally:
            conn.close()

    def container_status(self) -> Dict[str, Any]:
        info = self.is_available()
        if not info["enabled"]:
            return {**info, "reachable": False}
        encoded = urllib.parse.quote(self.container_name, safe="")
        try:
            status, body = self._request("GET", f"/containers/{encoded}/json", timeout=5.0)
            if status == 200:
                data = json.loads(body)
                state = data.get("State", {})
                return {
                    **info,
                    "reachable": True,
                    "running": bool(state.get("Running", False)),
                    "status": state.get("Status", "unknown"),
                    "startedAt": state.get("StartedAt", ""),
                }
            return {
                **info,
                "reachable": False,
                "error": f"HTTP {status}: {body[:200]}",
            }
        except Exception as exc:
            return {**info, "reachable": False, "error": str(exc)}

    def restart_container(self, wait_seconds: int = 10) -> Dict[str, Any]:
        info = self.is_available()
        if not info["enabled"]:
            raise RuntimeError(info["reason"] or "Docker restart is not configured")
        encoded = urllib.parse.quote(self.container_name, safe="")
        status, body = self._request(
            "POST",
            f"/containers/{encoded}/restart?t={int(wait_seconds)}",
            timeout=max(20.0, float(wait_seconds) + 15.0),
        )
        if status in (200, 204):
            return {"ok": True, "container": self.container_name}
        raise RuntimeError(f"Docker restart failed (HTTP {status}): {body[:300]}")
