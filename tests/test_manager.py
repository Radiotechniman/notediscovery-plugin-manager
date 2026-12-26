"""Comprehensive unit tests for PluginManager lifecycle, monorepo isolation, diffs & rollbacks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import AppConfig
from app.github_client import GitHubClient, GitHubError
from app.log_bus import LogBus
from app.manager import PluginManager
from app.notediscovery_client import NoteDiscoveryClient


ALPHA_V1 = '''"""Alpha Plugin v1."""
class Plugin:
    def __init__(self):
        self.name = "Alpha Plugin"
        self.version = "1.0.0"
        self.enabled = True
'''

ALPHA_V2 = '''"""Alpha Plugin v2 with improvements."""
class Plugin:
    def __init__(self):
        self.name = "Alpha Plugin"
        self.version = "1.1.0"
        self.enabled = True

    def setup(self, ctx):
        self.ctx = ctx
'''

BETA_V1 = '''"""Beta Plugin v1."""
class Plugin:
    def __init__(self):
        self.name = "Beta Plugin"
        self.version = "1.0.0"
        self.enabled = True
'''


class MockGitHub(GitHubClient):
    def __init__(self) -> None:
        super().__init__()
        self.files: Dict[str, str] = {
            "alpha/alpha.py": ALPHA_V1,
            "alpha/README.md": "# Alpha\nAlpha docs",
            "alpha/config.example.yaml": "plugins:\n  alpha:\n    enabled: true\n",
            "alpha/test_alpha.py": "assert True\n",
            "beta/beta.py": BETA_V1,
        }
        self.commits: Dict[str, Dict[str, Any]] = {
            "alpha/alpha.py": {
                "sha": "aaaa1111aaaa1111",
                "shortSha": "aaaa111",
                "message": "Initial alpha",
                "date": "2026-12-26T10:00:00Z",
                "author": "Tester",
                "htmlUrl": "",
            },
            "beta/beta.py": {
                "sha": "bbbb1111bbbb1111",
                "shortSha": "bbbb111",
                "message": "Initial beta",
                "date": "2026-12-26T10:00:00Z",
                "author": "Tester",
                "htmlUrl": "",
            },
        }

    def get_repo_info(self, repo: str) -> Dict[str, Any]:
        return {
            "repo": repo,
            "defaultBranch": "main",
            "description": "Mock monorepo",
            "stars": 1,
            "private": False,
            "htmlUrl": f"https://github.com/{repo}",
        }

    def get_tree(self, repo: str, ref: str) -> List[Dict[str, Any]]:
        return [{"type": "blob", "path": p, "sha": f"blob-{idx}"} for idx, p in enumerate(self.files)]

    def fetch_raw_file(self, repo: str, ref: str, file_path: str) -> str:
        if file_path not in self.files:
            raise GitHubError(f"Not found: {file_path}", status=404)
        return self.files[file_path]

    def get_path_latest_commit(self, repo: str, path: str, ref: str = "") -> Optional[Dict[str, Any]]:
        return self.commits.get(path)


class TestPluginManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.plugins_dir = Path(self.tmp.name) / "plugins"
        self.config = AppConfig(data_dir=self.data_dir, plugins_dir=self.plugins_dir)
        self.logs = LogBus()
        self.gh = MockGitHub()
        self.manager = PluginManager(self.config, self.logs, github=self.gh)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_install_only_one_plugin_from_monorepo(self) -> None:
        scan = self.manager.scan_repository("owner/monorepo")
        self.assertEqual([p["id"] for p in scan["plugins"]], ["alpha", "beta"])

        # Add & install ONLY alpha
        alpha = scan["plugins"][0]
        self.manager.add_custom_plugin({**alpha, "installNow": True})

        # PLUGINS_DIR must contain ONLY alpha.py (no beta.py, no README, no tests)
        files_in_plugins = sorted(p.name for p in self.plugins_dir.iterdir())
        self.assertEqual(files_in_plugins, ["alpha.py"])

        # README & config example must be cached in DATA_DIR/cache/alpha/
        docs = self.manager.get_plugin_docs("alpha")
        self.assertIn("# Alpha", docs["readme"])
        self.assertIn("plugins:", docs["configExample"])

        ov = self.manager.list_overview()
        self.assertTrue(ov["restartRequired"])
        self.assertEqual(ov["summary"]["installedCount"], 1)

    def test_monorepo_path_specific_update_diff_and_rollback(self) -> None:
        scan = self.manager.scan_repository("owner/monorepo")
        self.manager.add_custom_plugin({**scan["plugins"][0], "installNow": True})

        # Updating beta in the same monorepo must NOT trigger an update for alpha
        self.gh.commits["beta/beta.py"] = {
            "sha": "bbbb2222bbbb2222",
            "shortSha": "bbbb222",
            "message": "Bump beta only",
            "date": "2026-12-26T11:00:00Z",
            "author": "Tester",
            "htmlUrl": "",
        }
        check1 = self.manager.check_updates()
        self.assertEqual(check1["updatesAvailable"], 0)

        # Now update alpha on GitHub
        self.gh.files["alpha/alpha.py"] = ALPHA_V2
        self.gh.commits["alpha/alpha.py"] = {
            "sha": "aaaa2222aaaa2222",
            "shortSha": "aaaa222",
            "message": "Release v1.1.0",
            "date": "2026-12-26T12:00:00Z",
            "author": "Tester",
            "htmlUrl": "",
        }
        check2 = self.manager.check_updates()
        self.assertEqual(check2["updatesAvailable"], 1)

        # Diff preview shows added lines and version transition
        diff = self.manager.get_plugin_diff("alpha")
        self.assertEqual(diff["currentVersion"], "1.0.0")
        self.assertEqual(diff["remoteVersion"], "1.1.0")
        self.assertGreater(diff["addedLines"], 0)
        self.assertIn("+        self.version = \"1.1.0\"", diff["diff"])

        # Apply update -> creates backup of v1.0.0
        self.manager.install_or_update("alpha")
        self.assertIn("1.1.0", (self.plugins_dir / "alpha.py").read_text(encoding="utf-8"))
        backups = self.manager.list_backups("alpha")
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0]["version"], "1.0.0")

        # Rollback restores v1.0.0
        self.manager.rollback_plugin("alpha", backups[0]["backupId"])
        self.assertIn("1.0.0", (self.plugins_dir / "alpha.py").read_text(encoding="utf-8"))

    def test_local_modification_guard_and_syntax_check(self) -> None:
        scan = self.manager.scan_repository("owner/monorepo")
        self.manager.add_custom_plugin({**scan["plugins"][0], "installNow": True})

        # Simulate manual local edit
        (self.plugins_dir / "alpha.py").write_text(ALPHA_V1 + "\n# local edit\n", encoding="utf-8")
        ov = self.manager.list_overview()
        self.assertTrue(ov["installed"][0]["locallyModified"])

        # Update blocked without force=True
        self.gh.files["alpha/alpha.py"] = ALPHA_V2
        self.gh.commits["alpha/alpha.py"]["sha"] = "aaaa3333"
        with self.assertRaises(ValueError):
            self.manager.install_or_update("alpha", force=False)

        # Invalid remote Python syntax must be blocked even with force=True
        self.gh.files["alpha/alpha.py"] = "class Plugin:\n    def oops(:\n"
        with self.assertRaises(ValueError):
            self.manager.install_or_update("alpha", force=True)
        # Local file untouched
        self.assertIn("# local edit", (self.plugins_dir / "alpha.py").read_text(encoding="utf-8"))

        # Valid remote file succeeds with force=True
        self.gh.files["alpha/alpha.py"] = ALPHA_V2
        self.manager.install_or_update("alpha", force=True)
        self.assertIn("1.1.0", (self.plugins_dir / "alpha.py").read_text(encoding="utf-8"))

    def test_enable_disable_uninstall_and_unmanaged(self) -> None:
        # Drop an unmanaged local plugin directly into plugins/
        (self.plugins_dir / "local_note.py").write_text(BETA_V1, encoding="utf-8")
        ov = self.manager.list_overview()
        self.assertEqual(ov["summary"]["unmanagedCount"], 1)
        self.assertEqual(ov["installed"][0]["id"], "local_note")

        # Disable moves it out of PLUGINS_DIR into DATA_DIR/disabled/
        self.manager.set_plugin_enabled("local_note", False)
        self.assertFalse((self.plugins_dir / "local_note.py").exists())
        self.assertTrue((self.config.disabled_dir / "local_note.py").exists())

        # Enable moves it back
        self.manager.set_plugin_enabled("local_note", True)
        self.assertTrue((self.plugins_dir / "local_note.py").exists())

        # Link to GitHub repo
        self.manager.link_unmanaged_plugin(
            "local_note",
            {"repo": "owner/monorepo", "filePath": "beta/beta.py", "ref": "main"},
        )
        ov2 = self.manager.list_overview()
        self.assertTrue(ov2["installed"][0]["managed"])

        # Uninstall preserves backup
        self.manager.uninstall_plugin("local_note")
        self.assertFalse((self.plugins_dir / "local_note.py").exists())
        self.assertEqual(len(self.manager.list_backups("local_note")), 1)

    def test_config_yaml_detection_and_backup(self) -> None:
        cfg_file = Path(self.tmp.name) / "config.yaml"
        cfg_file.write_text("plugins:\n  alpha:\n    enabled: true\n", encoding="utf-8")
        self.assertTrue(NoteDiscoveryClient.has_plugin_config_block(str(cfg_file), "alpha"))
        self.assertFalse(NoteDiscoveryClient.has_plugin_config_block(str(cfg_file), "beta"))

        NoteDiscoveryClient.write_config_yaml(
            str(cfg_file),
            "plugins:\n  alpha:\n    enabled: false\n",
            self.config.backups_dir,
        )
        self.assertIn("enabled: false", cfg_file.read_text(encoding="utf-8"))
        backups = list((self.config.backups_dir / "_notediscovery_config").glob("config_*.yaml"))
        self.assertEqual(len(backups), 1)


if __name__ == "__main__":
    unittest.main()
