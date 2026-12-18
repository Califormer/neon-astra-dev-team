"""No user registries, installed tools, or external servers are required."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto_mount_caps as mount


class MountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = self.root / "registry.json"
        self.spec = {"name": "local", "transport": "stdio", "command": [sys.executable]}

    def test_no_literal_credential_fields(self):
        self.registry.write_text(json.dumps({"mcps": [self.spec | {"api_key": True}]}))
        with self.assertRaises(mount.RegistrySecurityError):
            mount._load_registry(self.registry)

    def test_overlay_and_explicit_cap_without_spawning(self):
        overlay = self.root / "overlay.json"
        overlay.write_text(json.dumps({"mcps": [self.spec | {"brief": "replacement"}]}))
        self.registry.write_text(json.dumps({"mcps": [self.spec, self.spec | {"name": "other"}]}))
        for file in ("skills.json", "cli.json"):
            (self.root / file).write_text("[]")
        with patch.object(mount.mcp_materialize, "materialize") as generate:
            report = mount.select_and_mount(
                "local", registry_path=self.registry, user_overlay=overlay, index_dir=self.root,
                skill_roots=[str(self.root)], mcpfs_root=self.root / "mcp", mount_root=self.root / "out",
                max_mcp=1, explicit_mcps=["local", "other"], dry_run=True,
            )
            generate.assert_not_called()
        self.assertEqual(report["guardrails"]["selected_mcp_count"], 1)
        self.assertEqual(report["mounted_mcps"][0]["brief"], "replacement")
        self.assertEqual(report["mounted_mcps"][0]["status"], "planned")

    def test_missing_env_blocks_materialization(self):
        with patch.dict(os.environ, {}, clear=True):
            result = mount._mount_one_mcp(self.spec | {"env_vars": ["REQUIRED"]},
                                          self.root, self.root, "auto", False, False, 12)
        self.assertEqual(result["status"], "skipped_missing_env")
        self.assertEqual(result["missing_env"], ["REQUIRED"])
