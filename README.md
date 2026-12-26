<p align="center">
  <img src="app/assets/icon.png" alt="NoteDiscovery Plugin Manager Icon" width="128" height="128">
</p>

# NoteDiscovery Plugin Manager

[![Test & Publish Docker Image](https://github.com/Radiotechniman/notediscovery-plugin-manager/actions/workflows/docker.yml/badge.svg)](https://github.com/Radiotechniman/notediscovery-plugin-manager/actions/workflows/docker.yml)

A lightweight, zero-dependency Python sidecar container for **[NoteDiscovery](https://github.com/gamosoft/NoteDiscovery)** that lets you browse, install, update, diff, enable/disable, and roll back NoteDiscovery plugins directly from GitHub repositories.

> **Docker Image (Multi-Arch `linux/amd64` & `linux/arm64`):**
> `ghcr.io/radiotechniman/notediscovery-plugin-manager:latest`
>
> **App Icon URL (for Homepage, Homarr, Portainer, Dockge, etc.):**
> `https://raw.githubusercontent.com/Radiotechniman/notediscovery-plugin-manager/main/app/assets/icon.png` (or `http://<host>:8088/icon.png`)

---

## Features

- **Monorepo & Multi-Plugin Repository Support:** Paste any GitHub repo (`owner/repo`), folder URL, or direct `.py` file URL. When a repository contains multiple plugin folders (such as [`Radiotechniman/notediscovery_plugins`](https://github.com/Radiotechniman/notediscovery_plugins)) or multiple scripts (such as [`gamosoft/NoteDiscovery/plugins/contrib`](https://github.com/gamosoft/NoteDiscovery/tree/main/plugins/contrib)), the built-in scanner detects every valid NoteDiscovery plugin so you can choose to install **just 1 specific plugin** — placing only its `.py` file into NoteDiscovery's `plugins/` folder while keeping `README.md`, `config.example.yaml`, and tests out of it.
- **Path-Specific Update Detection (Monorepo-Safe):** Checks GitHub commits specifically for each plugin's file or subfolder (`commits?path=...`) alongside content SHA256 and `Plugin.version`. Updating Plugin B in a monorepo never triggers false update alerts for Plugin A.
- **Separated Catalog & Custom Lists:**
  - `default_plugins.json`: preconfigured with `Radiotechniman/notediscovery_plugins` and `gamosoft/NoteDiscovery` (`plugins/contrib`), and optionally refreshed from a remote GitHub raw URL.
  - `custom_plugins.json`: stored locally in `/data` so refreshing the default catalog never overwrites your custom plugins or repository sources.
- **Safe Static AST Validation:** Before writing any `.py` file into NoteDiscovery's `plugins/` folder, Python's `ast` module verifies valid Python syntax and extracts `Plugin` class metadata (`name`, `version`, hooks, routes, docstring, and referenced environment variables) without executing untrusted code.
- **Code Diff Viewer & Local-Edit Protection:** Preview color-coded unified diffs before applying updates. Tracks SHA256 hashes and warns before overwriting a locally modified plugin file.
- **Automatic Backups & 1-Click Rollback:** Every update, rollback, or uninstall saves a timestamped backup in `/data/backups/<plugin_id>/`.
- **1-Click Enable / Disable:** Moves disabled plugins cleanly into `/data/disabled/` so NoteDiscovery's `plugins/` folder stays spotless.
- **Local / Unmanaged Plugin Discovery:** Detects `.py` files placed manually in `plugins/` and lets you inspect, enable/disable, or link them to a GitHub repository.
- **Built-in README, Config Example & Optional `config.yaml` Editor:** Caches sibling `README.md` and `config.example.yaml` files in `/data/cache/`. When you optionally mount NoteDiscovery's `config.yaml`, you can also inspect and edit it right from the UI (with automatic backups before every save).
- **Optional NoteDiscovery Integration:**
  - Live health check and `/api/plugins/<id>/status` probing via `NOTEDISCOVERY_URL`.
  - Clear **"Restart required"** banner after changes + optional 1-click container restart via Docker socket or `docker-socket-proxy` (`NOTEDISCOVERY_CONTAINER`).
  - Optional per-plugin auto-update and webhook notifications (Discord, ntfy, Gotify, Homey webhook, or generic JSON).
- **Single-File Web UI & Multilingual (i18n):** Fast, dependency-free dark/light Web UI with live SSE logs, optional Bearer token authentication, and auto-discovered `locales/*.json` (`en` and `nl` built in).

---

## Quick Start (Docker Compose Sidecar)

Add `notediscovery-plugin-manager` alongside your `notediscovery` service. It keeps its own persistent `/data` directory while sharing NoteDiscovery's `plugins/` directory:

```yaml
services:
  notediscovery:
    image: ghcr.io/gamosoft/notediscovery:latest
    container_name: notediscovery
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - ./data:/app/data
      - ./plugins:/app/plugins

  notediscovery-plugin-manager:
    image: ghcr.io/radiotechniman/notediscovery-plugin-manager:latest
    container_name: notediscovery-plugin-manager
    restart: unless-stopped
    ports:
      - "8088:8088"
    environment:
      - DEFAULT_LANGUAGE=en
      - DATA_DIR=/data
      - PLUGINS_DIR=/plugins
      - NOTEDISCOVERY_URL=http://notediscovery:8000
    volumes:
      - ./manager-data:/data
      - ./plugins:/plugins
```

Start the sidecar and open **`http://<host>:8088`**:

```bash
docker compose up -d
```

To build locally from source instead of pulling from GHCR:

```bash
docker build -t notediscovery-plugin-manager .
docker run -d --name notediscovery-plugin-manager \
  -p 8088:8088 \
  -v "$(pwd)/manager-data:/data" \
  -v "$(pwd)/plugins:/plugins" \
  notediscovery-plugin-manager
```

---

## Environment Variables

Most settings can also be changed at runtime from the **Settings** modal (persisted to `/data/settings.json`).

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HOST` | `0.0.0.0` | HTTP bind address |
| `PORT` | `8088` | Web UI & API port |
| `DEFAULT_LANGUAGE` | `nl` | Default Web UI language (`en`, `nl`, or any file added to `locales/`) |
| `DATA_DIR` | `/data` | Sidecar's own persistent directory (`state.json`, `custom_plugins.json`, `backups/`, `disabled/`, `cache/`) |
| `PLUGINS_DIR` | `/plugins` | Shared NoteDiscovery `plugins/` directory |
| `AUTH_TOKEN` | *(empty)* | Optional Bearer access token protecting the Web UI & API |
| `GITHUB_TOKEN` | *(empty)* | Optional GitHub PAT (raises API limit to 5,000 req/hr & enables private repos) |
| `DEFAULT_CATALOG_URL` | *(empty)* | Optional raw URL for `default_plugins.json` (falls back to bundled catalog) |
| `CHECK_INTERVAL_MINUTES` | `60` | Background update check interval (`0` = disabled) |
| `MAX_BACKUPS_PER_PLUGIN` | `10` | Maximum timestamped backups retained per plugin |
| `NOTEDISCOVERY_URL` | *(empty)* | Optional NoteDiscovery URL (e.g. `http://notediscovery:8000`) for live health & plugin status |
| `NOTEDISCOVERY_CONFIG` | *(empty)* | Optional mounted path to NoteDiscovery's `config.yaml` (e.g. `/config/config.yaml`) |
| `NOTEDISCOVERY_CONTAINER` | *(empty)* | Optional Docker container name to enable 1-click restart |
| `DOCKER_HOST` | *(empty)* | Optional Docker proxy URL (e.g. `http://docker-socket-proxy:2375`); defaults to `/var/run/docker.sock` |
| `AUTO_RESTART_AFTER_UPDATE` | `false` | Automatically restart NoteDiscovery after installing/updating a plugin |
| `WEBHOOK_URL` | *(empty)* | Optional webhook URL (auto-formatted for Discord, ntfy, Gotify, Homey, or generic JSON) |
| `WEBHOOK_EVENTS` | `update_available,install_succeeded,install_failed,auto_update` | Comma-separated events that trigger webhooks |

---

## `default_plugins.json` Schema

You can host your own `default_plugins.json` and point `DEFAULT_CATALOG_URL` to its raw GitHub URL:

```json
{
  "schemaVersion": 1,
  "updatedAt": "2026-12-26T00:00:00Z",
  "sources": [
    {
      "id": "radiotechniman-plugins",
      "name": "Radiotechniman NoteDiscovery Plugins",
      "repo": "Radiotechniman/notediscovery_plugins",
      "ref": "main",
      "subpath": "",
      "description": "Community NoteDiscovery plugins."
    }
  ],
  "plugins": [
    {
      "id": "mealie_sync",
      "name": "Mealie Intelligent Sync",
      "repo": "Radiotechniman/notediscovery_plugins",
      "ref": "main",
      "subpath": "mealie_sync",
      "filePath": "mealie_sync/mealie_sync.py",
      "targetName": "mealie_sync.py",
      "installMode": "file",
      "description": "Syncs Mealie recipes, meal plans, and shopping lists into NoteDiscovery."
    }
  ]
}
```

---

## REST API Overview

| Method & Endpoint | Description |
| :--- | :--- |
| `GET /` | Single-file Web UI |
| `GET /api/health` | Public health check |
| `GET /api/overview?live=1` | Installed, catalog, sources, summary counts, restart & NoteDiscovery status |
| `POST /api/scan` | Scan any GitHub repo/URL and list individual discovered plugins |
| `POST /api/catalog/refresh` | Refresh remote `default_plugins.json` and scan all repository sources |
| `POST /api/check` | Check installed plugins for path-specific GitHub updates |
| `POST /api/plugins/custom` | Add a custom plugin (optionally `installNow: true`) |
| `DELETE /api/plugins/custom/:id` | Remove a plugin from `custom_plugins.json` |
| `POST /api/sources` / `DELETE /api/sources/:id` | Add or remove custom repository sources |
| `POST /api/plugins/:id/install` | Install or update a plugin (`{ force?: true }`) |
| `POST /api/plugins/update-all` | Update all plugins with pending updates |
| `DELETE /api/plugins/:id` | Uninstall a plugin (creates backup first) |
| `POST /api/plugins/:id/enable` / `disable` | Enable or disable a plugin |
| `POST /api/plugins/:id/auto-update` | Toggle per-plugin auto-update (`{ enabled: true/false }`) |
| `POST /api/plugins/:id/link` | Link a local/unmanaged `.py` plugin to a GitHub repo |
| `GET /api/plugins/:id/diff` | Unified code diff between installed and remote plugin |
| `GET /api/plugins/:id/docs` | README, `config.example.yaml`, docstring, detected env vars & hooks |
| `GET /api/plugins/:id/backups` | List versioned backups for a plugin |
| `POST /api/plugins/:id/rollback` | Restore a specific backup (`{ backupId }`) |
| `GET /api/settings` / `PUT /api/settings` | View or update runtime settings |
| `POST /api/notediscovery/restart` | Restart NoteDiscovery via Docker API |
| `GET /api/notediscovery/config` / `PUT` | Read or save mounted `config.yaml` (auto-backed up) |
| `GET /api/backup/export` / `POST /api/backup/import` | Export or import manager configuration JSON |
| `GET /api/logs` | Live SSE log stream (`?stream=1`) or JSON polling (`?since=<id>`) |

---

## Adding a New Language (i18n)

Copy `locales/en.json` to `locales/<lang>.json` (ISO 639-1 code) and translate the string values while keeping placeholders like `__count__` and `__name__` intact. The Web UI language selector and `/api/i18n/:lang` automatically discover all JSON files in `locales/`.

---

## Local Development & Tests

No external packages or `pip install` needed — Python 3.9+ standard library only:

```bash
# Run unit & integration tests
python3 -m unittest discover -s tests -v

# Run locally
DATA_DIR=./data PLUGINS_DIR=./plugins-test PORT=8088 python3 -m app.main
```

---

## Credits

Created by **Radiotechniman** with contributor **Gemini**.

Licensed under the [MIT License](./LICENSE).
