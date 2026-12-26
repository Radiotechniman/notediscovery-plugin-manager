"""Unit tests for GitHub URL parsing and monorepo plugin scanning."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List

from app.github_client import GitHubClient, GitHubError, parse_repo_input, sanitize_rel_path


PLUGIN_A_SRC = '''"""Plugin Alpha summary."""
class Plugin:
    def __init__(self):
        self.name = "Alpha Plugin"
        self.version = "1.0.0"
        self.enabled = True
'''

PLUGIN_B_SRC = '''"""Plugin Beta summary."""
class Plugin:
    def __init__(self):
        self.name = "Beta Plugin"
        self.version = "2.1.0"
        self.enabled = True
'''


class FakeGitHubForScan(GitHubClient):
    def get_repo_info(self, repo: str) -> Dict[str, Any]:
        return {
            "repo": repo,
            "defaultBranch": "main",
            "description": "Multi-plugin test repo",
            "stars": 5,
            "private": False,
            "htmlUrl": f"https://github.com/{repo}",
        }

    def get_tree(self, repo: str, ref: str) -> List[Dict[str, Any]]:
        return [
            {"type": "blob", "path": "README.md", "sha": "s0"},
            {"type": "blob", "path": "alpha/alpha.py", "sha": "sa"},
            {"type": "blob", "path": "alpha/README.md", "sha": "sa_r"},
            {"type": "blob", "path": "alpha/config.example.yaml", "sha": "sa_c"},
            {"type": "blob", "path": "alpha/test_alpha.py", "sha": "sa_t"},
            {"type": "blob", "path": "beta/beta.py", "sha": "sb"},
            {"type": "blob", "path": "scripts/helper.py", "sha": "sh"},
            {"type": "blob", "path": "not_a_plugin.py", "sha": "sn"},
        ]

    def fetch_raw_file(self, repo: str, ref: str, file_path: str) -> str:
        mapping = {
            "alpha/alpha.py": PLUGIN_A_SRC,
            "beta/beta.py": PLUGIN_B_SRC,
            "not_a_plugin.py": "x = 1\n",
        }
        if file_path not in mapping:
            raise GitHubError("Not found", status=404)
        return mapping[file_path]


class TestGitHubClient(unittest.TestCase):
    def test_parse_repo_inputs(self) -> None:
        self.assertEqual(
            parse_repo_input("Radiotechniman/notediscovery_plugins"),
            {"repo": "Radiotechniman/notediscovery_plugins", "ref": "", "subpath": "", "filePath": ""},
        )
        self.assertEqual(
            parse_repo_input("https://github.com/gamosoft/NoteDiscovery/tree/main/plugins/contrib"),
            {"repo": "gamosoft/NoteDiscovery", "ref": "main", "subpath": "plugins/contrib", "filePath": ""},
        )
        self.assertEqual(
            parse_repo_input("https://github.com/Radiotechniman/notediscovery_plugins/blob/main/mealie_sync/mealie_sync.py"),
            {
                "repo": "Radiotechniman/notediscovery_plugins",
                "ref": "main",
                "subpath": "mealie_sync",
                "filePath": "mealie_sync/mealie_sync.py",
            },
        )

    def test_reject_invalid_and_traversal(self) -> None:
        with self.assertRaises(ValueError):
            parse_repo_input("https://example.com/foo/bar")
        with self.assertRaises(ValueError):
            sanitize_rel_path("../../etc/passwd")

    def test_scan_monorepo_discovers_only_real_plugins(self) -> None:
        gh = FakeGitHubForScan()
        res = gh.scan_repo_plugins("Radiotechniman/notediscovery_plugins")
        ids = [p["id"] for p in res["plugins"]]
        self.assertEqual(ids, ["alpha", "beta"])
        alpha = res["plugins"][0]
        self.assertEqual(alpha["name"], "Alpha Plugin")
        self.assertEqual(alpha["version"], "1.0.0")
        self.assertEqual(alpha["readmePath"], "alpha/README.md")
        self.assertEqual(alpha["configExamplePath"], "alpha/config.example.yaml")
        self.assertEqual(alpha["targetName"], "alpha.py")


if __name__ == "__main__":
    unittest.main()
