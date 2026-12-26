"""Unit tests for static Python AST plugin inspection and version comparison."""

from __future__ import annotations

import unittest

from app.plugin_inspector import compare_versions, inspect_plugin_source


VALID_PLUGIN = '''"""
Awesome Sync Plugin
===================

Syncs awesome data into NoteDiscovery.
Uses `AWESOME_API_KEY` and `AWESOME_URL`.
"""
import os

class Plugin:
    def __init__(self):
        self.name = "Awesome Sync"
        self.version = "1.2.3"
        self.enabled = True
        self.url = os.getenv("AWESOME_URL", "")
        self.token = os.environ.get("AWESOME_TOKEN", "")

    def setup(self, ctx):
        pass

    def on_note_save(self, note):
        return note

    def get_routes(self):
        return None
'''


class TestPluginInspector(unittest.TestCase):
    def test_valid_plugin_metadata(self) -> None:
        insp = inspect_plugin_source(VALID_PLUGIN, filename="awesome_sync.py")
        self.assertTrue(insp.valid)
        self.assertTrue(insp.has_plugin_class)
        self.assertEqual(insp.plugin_class_name, "Plugin")
        self.assertEqual(insp.name, "Awesome Sync")
        self.assertEqual(insp.version, "1.2.3")
        self.assertTrue(insp.enabled_default)
        self.assertTrue(insp.has_routes)
        self.assertIn("setup", insp.hooks)
        self.assertIn("on_note_save", insp.hooks)
        self.assertIn("AWESOME_URL", insp.env_vars)
        self.assertIn("AWESOME_TOKEN", insp.env_vars)
        self.assertIn("AWESOME_API_KEY", insp.env_vars)
        self.assertTrue(len(insp.sha256) == 64)

    def test_syntax_error_rejected(self) -> None:
        insp = inspect_plugin_source("class Plugin:\n    def broken(:\n        pass\n")
        self.assertFalse(insp.valid)
        self.assertIn("syntax error", insp.error.lower())

    def test_missing_plugin_class(self) -> None:
        insp = inspect_plugin_source("def helper():\n    return 42\n")
        self.assertTrue(insp.valid)
        self.assertFalse(insp.has_plugin_class)
        self.assertIn("Plugin class", insp.error)

    def test_compare_versions(self) -> None:
        self.assertEqual(compare_versions("1.0.0", "1.0.1"), -1)
        self.assertEqual(compare_versions("v1.2.0", "1.10.0"), -1)
        self.assertEqual(compare_versions("2.0.0", "1.9.9"), 1)
        self.assertEqual(compare_versions("1.0.0", "1.0.0"), 0)
        self.assertEqual(compare_versions("", "1.0.0"), 0)


if __name__ == "__main__":
    unittest.main()
