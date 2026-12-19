"""Exercise the packager with two disposable repositories."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from test_helpers import setUpModule as setUpModule

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from package_release import OSS_CORE_FILES, package_release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / "bundle.zip"
        self.roots = [Path(temp.name) / name for name in ("core", "tools")]
        for root in self.roots:
            root.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
            (root / "code").write_text("tracked")
            (root / "__pycache__").mkdir()
            (root / "__pycache__/old.pyc").write_bytes(b"compiled")
            subprocess.run(["git", "add", "-f", "."], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "source"], cwd=root, check=True)

    def test_dirty_sources_do_not_replace_bundle(self):
        self.output.write_bytes(b"prior bundle")
        for root in self.roots:
            changed = root / "new"
            changed.touch()
            with self.assertRaisesRegex(ValueError, "git_dirty=True"):
                package_release(self.output, *self.roots)
            self.assertEqual(self.output.read_bytes(), b"prior bundle")
            changed.unlink()

    def test_clean_bundle_has_exact_coverage(self):
        report = package_release(self.output, *self.roots)
        self.assertFalse(report["HAS_PYCACHE"])
        with zipfile.ZipFile(self.output) as archive:
            files = set(archive.namelist())
            self.assertEqual(files, {"neon-astra-dev-team/code", "tool-library/code",
                                     "BUILD_METADATA.json", "SHA256SUMS"})
            meta = json.loads(archive.read("BUILD_METADATA.json"))
            self.assertFalse(meta["git_dirty"])
            paths = {line[66:] for line in archive.read("SHA256SUMS").decode().splitlines()}
            self.assertEqual(paths, files - {"SHA256SUMS"})

    def test_oss_omits_history_and_requires_both_licenses(self):
        with self.assertRaisesRegex(ValueError, "missing OSS files"):
            package_release(self.output, *self.roots, oss=True)
        for root, names in zip(self.roots, [OSS_CORE_FILES | {"docs/history/design.md"}, {"LICENSE"}]):
            for name in names:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("release fixture")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "docs"], cwd=root, check=True)
        for oss in (False, True):
            package_release(self.output, *self.roots, oss=oss)
            with zipfile.ZipFile(self.output) as archive:
                names = archive.namelist()
                self.assertEqual("neon-astra-dev-team/docs/history/design.md" in names, not oss)
                self.assertIn("tool-library/LICENSE", names)
                self.assertIn("neon-astra-dev-team/.github/workflows/ci.yml", names)
                self.assertFalse(json.loads(archive.read("BUILD_METADATA.json"))["git_dirty"])
        tools = self.roots[1]
        (tools / "code").write_text("/home/" + "example/private")
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qam", "accidental path"], cwd=tools, check=True)
        with self.assertRaisesRegex(ValueError, "private reference"):
            package_release(self.output, *self.roots, oss=True)

    def test_complexity_source_checks_supports_wheel_layout(self):
        from na_core.complexity import source_checks

        with tempfile.TemporaryDirectory() as tmp:
            pkg_root = Path(tmp) / "neon_astra"
            scripts_dir = pkg_root / "_scripts" / "na_core"
            scripts_dir.mkdir(parents=True)
            (scripts_dir / "__init__.py").write_text('"""Import-free."""\n', encoding="utf-8")
            (scripts_dir / "sample.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            (pkg_root / "_scripts" / "complexity_baseline.json").write_text(
                json.dumps({"neon-astra-dev-team/scripts/na_core/sample.py::ok": 101}),
                encoding="utf-8",
            )
            checks = {row["case"]: row for row in source_checks(pkg_root, None)}
            self.assertTrue(checks["zero_import"]["passed"], checks)
            self.assertTrue(checks["complexity"]["passed"], checks)

