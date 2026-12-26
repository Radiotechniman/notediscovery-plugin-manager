"""Main entrypoint for NoteDiscovery Plugin Manager sidecar."""

from __future__ import annotations

import logging
import signal
import sys
import threading
from typing import Optional

from . import __version__
from .config import AppConfig
from .i18n import I18nStore
from .log_bus import LogBus
from .manager import PluginManager
from .server import PluginManagerHTTPServer


class UpdateScheduler:
    """Periodic background update checker that reacts cleanly to config changes and shutdown."""

    def __init__(self, config: AppConfig, manager: PluginManager, logs: LogBus) -> None:
        self.config = config
        self.manager = manager
        self.logs = logs
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="ndpm-scheduler", daemon=True)
        self._thread.start()

    def notify_config_changed(self) -> None:
        self._wakeup.set()

    def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()

    def _run(self) -> None:
        # Initial catalog scan shortly after startup if no source plugins have been cached yet
        if self._stop.wait(3.0):
            return
        try:
            overview = self.manager.list_overview()
            if not overview.get("lastCatalogRefreshAt") and overview.get("sources"):
                self.logs.info("Running initial repository source discovery...")
                self.manager.refresh_catalog()
        except Exception as exc:
            self.logs.warn(f"Initial catalog scan skipped: {exc}")

        while not self._stop.is_set():
            interval_min = int(self.config.get("checkIntervalMinutes") or 0)
            if interval_min <= 0:
                self._wakeup.wait(60.0)
                self._wakeup.clear()
                continue

            triggered = self._wakeup.wait(timeout=interval_min * 60.0)
            if self._stop.is_set():
                break
            if triggered:
                self._wakeup.clear()
                continue

            try:
                self.manager.check_updates(refresh_catalog=False)
            except Exception as exc:
                self.logs.error(f"Scheduled update check failed: {exc}")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )

    config = AppConfig()
    logs = LogBus()
    i18n = I18nStore()
    manager = PluginManager(config=config, logs=logs)
    scheduler = UpdateScheduler(config=config, manager=manager, logs=logs)

    server = PluginManagerHTTPServer(
        (config.host, config.port),
        config=config,
        manager=manager,
        logs=logs,
        i18n=i18n,
        on_settings_updated=scheduler.notify_config_changed,
    )

    def _shutdown(signum: int, _frame: object) -> None:
        logs.info(f"Received signal {signum}, shutting down...")
        scheduler.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    logs.info(
        f"NoteDiscovery Plugin Manager v{__version__} listening on http://{config.host}:{config.port}"
    )
    logs.info(f"Data directory: {config.data_dir} | Plugins directory: {config.plugins_dir}")
    scheduler.start()

    try:
        server.serve_forever()
    finally:
        scheduler.stop()
        server.server_close()


if __name__ == "__main__":
    main()
