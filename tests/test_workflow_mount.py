import concurrent.futures
import os
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import require_local_git_config, setUpModule
else:
    from test_helpers import require_local_git_config, setUpModule
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import workflow_mount  # noqa: E402


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(repo), check=True)


def _git_status(repo: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout


class TestWorkflowMount(unittest.TestCase):
    def test_mount_idempotent_and_zero_residue_unmount_in_git_repo(self) -> None:
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            # P1-03: Tracked CLAUDE.md must stay 100% untouched; mount uses CLAUDE.local.md so git status stays clean
            orig_claude = "# Existing Claude Rules\nKeep it simple."
            (repo / "CLAUDE.md").write_text(orig_claude, encoding="utf-8")
            subprocess.run(["git", "add", "CLAUDE.md"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-qm", "add claude"], cwd=str(repo), check=True)

            # P1-08: Unrelated untracked src/AGENTS.md must remain visible in git status
            (repo / "src").mkdir()
            (repo / "src" / "AGENTS.md").write_text("# Nested\n", encoding="utf-8")

            res1 = workflow_mount.mount_workspace(
                repo,
                clients=["gemini", "codex", "claude"],
                auth_mode="auto",
                env={},
                which_fn=lambda b: f"/usr/bin/{b}",
            )
            self.assertTrue(res1["mounted"])
            self.assertEqual(res1["runtimes"]["codex"]["resolved_auth"], "cli")
            self.assertEqual(res1["runtimes"]["claude"]["resolved_auth"], "cli")
            self.assertEqual(res1["runtimes"]["gemini"]["resolved_auth"], "cli")
            self.assertTrue((repo / "GEMINI.md").exists())
            self.assertTrue((repo / "AGENTS.md").exists())
            self.assertTrue((repo / "CLAUDE.local.md").exists())
            self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), orig_claude)

            st_mounted = _git_status(repo)
            self.assertNotIn("GEMINI.md", st_mounted)
            self.assertNotIn("CLAUDE.md", st_mounted)
            self.assertNotIn("CLAUDE.local.md", st_mounted)
            self.assertNotIn(".neon-astra", st_mounted)
            self.assertIn("src/", st_mounted)

            # Idempotent re-mount
            res2 = workflow_mount.mount_workspace(
                repo,
                clients=["gemini", "codex", "claude"],
                auth_mode="auto",
                env={},
                which_fn=lambda b: f"/usr/bin/{b}",
            )
            self.assertTrue(res2["mounted"])
            local_txt = (repo / "CLAUDE.local.md").read_text(encoding="utf-8")
            self.assertEqual(local_txt.count(workflow_mount.MARKER_START_PREFIX), 1)
            self.assertEqual(local_txt.count(workflow_mount.MARKER_END), 1)

            unm = workflow_mount.unmount_workspace(repo)
            self.assertFalse(unm["mounted"])
            self.assertFalse((repo / "GEMINI.md").exists())
            self.assertFalse((repo / "AGENTS.md").exists())
            self.assertFalse((repo / "CLAUDE.local.md").exists())
            self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), orig_claude)
            self.assertTrue(unm["git_exclude_cleaned"])
            self.assertTrue(unm["state_dir_removed"])

    def test_auth_modes_with_and_without_api_keys_never_persist_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            fake_env = {
                "OPENAI_API_KEY": "sk-secret-openai-value-12345",
                "ANTHROPIC_API_KEY": "sk-ant-secret-value-67890",
                "GEMINI_API_KEY": "AIza-secret-gemini-value-abcde",
            }
            res = workflow_mount.mount_workspace(
                ws,
                clients=["gemini", "codex", "claude"],
                auth_mode="auto",
                env=fake_env,
                which_fn=lambda _b: None,
            )
            self.assertEqual(res["runtimes"]["codex"]["resolved_auth"], "api-key")
            self.assertEqual(res["runtimes"]["claude"]["resolved_auth"], "api-key")
            self.assertEqual(res["runtimes"]["gemini"]["resolved_auth"], "api-key")
            self.assertTrue(all(v["ready"] for v in res["runtimes"].values()))

            for p in ws.rglob("*"):
                if p.is_file():
                    body = p.read_text(encoding="utf-8")
                    for secret in fake_env.values():
                        self.assertNotIn(secret, body, msg=f"secret leaked into {p}")

            res_cli = workflow_mount.mount_workspace(
                ws,
                clients=["codex"],
                auth_mode="cli",
                env=fake_env,
                which_fn=lambda b: f"/usr/local/bin/{b}" if b == "codex" else None,
            )
            self.assertEqual(res_cli["runtimes"]["codex"]["resolved_auth"], "cli")
            self.assertTrue(res_cli["runtimes"]["codex"]["ready"])

            (ws / ".neon-astra" / "mount.json").unlink()
            unm = workflow_mount.unmount_workspace(ws)
            self.assertFalse(unm["mounted"])
            self.assertFalse((ws / "AGENTS.md").exists())
            self.assertFalse((ws / "CLAUDE.md").exists())
            self.assertFalse((ws / "GEMINI.md").exists())

    def test_symlink_atomic_prevalidation_crlf_mode_concurrency_and_worktrees(self) -> None:
        # P1-05: Symlinked AGENTS.md in default all-client mount must fail atomically without creating GEMINI.md
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            outside = Path(tmp) / "outside.md"
            outside.write_text("do not touch\n", encoding="utf-8")
            (ws / "AGENTS.md").symlink_to(outside)

            with self.assertRaises(ValueError):
                workflow_mount.mount_workspace(ws, clients=["gemini", "codex", "claude"])
            self.assertFalse((ws / "GEMINI.md").exists())
            self.assertFalse((ws / "CLAUDE.md").exists())
            self.assertFalse((ws / ".neon-astra" / "mount.json").exists())
            self.assertEqual(outside.read_text(encoding="utf-8"), "do not touch\n")

            # Preserve state.db on default unmount, purge on --purge-state
            workflow_mount.mount_workspace(ws, clients=["gemini"], env={}, which_fn=lambda _b: None)
            db = ws / ".neon-astra" / "state.db"
            db.write_text("ledger", encoding="utf-8")
            unm1 = workflow_mount.unmount_workspace(ws)
            self.assertFalse(unm1["state_dir_removed"])
            self.assertTrue(db.exists())
            unm2 = workflow_mount.unmount_workspace(ws, purge_state=True)
            self.assertTrue(unm2["state_dir_removed"])
            self.assertFalse((ws / ".neon-astra").exists())

        # P1-04: Exact CRLF, blank lines, and info/exclude 0644 mode preserved across double mount + unmount
        with tempfile.TemporaryDirectory() as tmp2:
            repo2 = Path(tmp2) / "repo2"
            _init_git_repo(repo2)
            ex_file = repo2 / ".git" / "info" / "exclude"
            os.chmod(ex_file, 0o644)
            orig_bytes = b"A\r\n\r\n\r\nB\r\n"
            (repo2 / "AGENTS.md").write_bytes(orig_bytes)
            workflow_mount.mount_workspace(repo2, clients=["codex"], env={}, which_fn=lambda _b: None)
            workflow_mount.mount_workspace(repo2, clients=["codex"], env={}, which_fn=lambda _b: None)
            workflow_mount.unmount_workspace(repo2)
            self.assertEqual((repo2 / "AGENTS.md").read_bytes(), orig_bytes)
            self.assertEqual(ex_file.stat().st_mode & 0o777, 0o644)

        # P1-06 + P1-07: Concurrent mounts preserve all clients, and linked worktrees own independent exclude blocks
        with tempfile.TemporaryDirectory() as tmp3:
            repo3 = Path(tmp3) / "repo3"
            wt3 = Path(tmp3) / "wt3"
            _init_git_repo(repo3)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-branch", str(wt3)], cwd=str(repo3), check=True)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(workflow_mount.mount_workspace, repo3, clients=["codex"], env={}, which_fn=lambda _b: None)
                f2 = pool.submit(workflow_mount.mount_workspace, repo3, clients=["claude"], env={}, which_fn=lambda _b: None)
                f1.result()
                f2.result()
            st = workflow_mount.status_workspace(repo3, env={}, which_fn=lambda _b: None)
            self.assertEqual(set(st["saved_state"]["clients"]), {"codex", "claude"})
            workflow_mount.mount_workspace(wt3, clients=["claude"], env={}, which_fn=lambda _b: None)
            workflow_mount.unmount_workspace(repo3)
            self.assertEqual(_git_status(wt3), "")
            workflow_mount.unmount_workspace(wt3)
            self.assertEqual(_git_status(wt3), "")

        # R19 P1-09 + R20 P1-07: Symlinked .git/info/exclude is never touched; symlinked per-worktree exclude fails atomically
        with tempfile.TemporaryDirectory() as tmp4:
            repo4 = Path(tmp4) / "repo4"
            _init_git_repo(repo4)
            shared_ex = Path(tmp4) / "shared_exclude"
            shared_ex.write_text("# shared\n", encoding="utf-8")
            ex_link = repo4 / ".git" / "info" / "exclude"
            ex_link.unlink()
            ex_link.symlink_to(shared_ex)
            workflow_mount.mount_workspace(repo4, clients=["codex"], env={}, which_fn=lambda _b: None)
            self.assertEqual(shared_ex.read_text(encoding="utf-8"), "# shared\n")
            workflow_mount.unmount_workspace(repo4)
            self.assertEqual(shared_ex.read_text(encoding="utf-8"), "# shared\n")

            wt_ex_link = repo4 / ".git" / "neon-astra-exclude"
            wt_ex_link.symlink_to(shared_ex)
            with self.assertRaises(ValueError):
                workflow_mount.mount_workspace(repo4, clients=["gemini", "codex"], env={}, which_fn=lambda _b: None)
            self.assertEqual(shared_ex.read_text(encoding="utf-8"), "# shared\n")
            self.assertFalse((repo4 / "GEMINI.md").exists())
            self.assertFalse((repo4 / "AGENTS.md").exists())

    def test_v321_r20_mount_regressions(self) -> None:
        # P1-04: Switching to a branch tracking AGENTS.override.md must not dirty it on remount
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            (repo / "AGENTS.md").write_text("# base\n", encoding="utf-8")
            subprocess.run(["git", "add", "AGENTS.md"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-qm", "track agents"], cwd=str(repo), check=True)
            workflow_mount.mount_workspace(repo, clients=["codex"], env={}, which_fn=lambda _b: None)
            self.assertTrue((repo / "AGENTS.override.md").exists())

            subprocess.run(["git", "checkout", "-qb", "with-override"], cwd=str(repo), check=True)
            (repo / "AGENTS.override.md").unlink()
            (repo / "AGENTS.override.md").write_text("# tracked override\n", encoding="utf-8")
            subprocess.run(["git", "add", "-f", "AGENTS.override.md"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-qm", "track override"], cwd=str(repo), check=True)
            with self.assertRaises(ValueError):
                workflow_mount.mount_workspace(repo, clients=["codex"], env={}, which_fn=lambda _b: None)
            self.assertEqual(_git_status(repo), "")

        # P1-05: Mounted primary repo exclude must NOT affect unmounted linked worktrees (existing or newly added)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            wt = Path(tmp) / "wt"
            _init_git_repo(repo)
            workflow_mount.mount_workspace(repo, clients=["codex"], env={}, which_fn=lambda _b: None)
            self.assertEqual(_git_status(repo), "")
            subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-iso", str(wt)], cwd=str(repo), check=True)
            (wt / "AGENTS.md").write_text("# user file in wt\n", encoding="utf-8")
            (wt / "src.txt").write_text("code\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(wt), check=True)
            staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=str(wt), text=True, capture_output=True, check=True).stdout.splitlines()
            self.assertEqual(sorted(staged), ["AGENTS.md", "src.txt"])

        # P1-06: Pre-existing regular file .neon-astra fails atomically without leaving exclude rules behind
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            (repo / ".neon-astra").write_text("blocker", encoding="utf-8")
            with self.assertRaises(ValueError):
                workflow_mount.mount_workspace(repo, clients=["codex"], env={}, which_fn=lambda _b: None)
            self.assertFalse((repo / "AGENTS.md").exists())
            (repo / "AGENTS.md").write_text("# user doc\n", encoding="utf-8")
            self.assertIn("AGENTS.md", _git_status(repo))

        # P1-07: Symlinked AGENTS.md or exclude during unmount fails atomically before deleting GEMINI.md
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            workflow_mount.mount_workspace(repo, clients=["gemini", "codex", "claude"], env={}, which_fn=lambda _b: None)
            outside = Path(tmp) / "outside.md"
            outside.write_text("keep\n", encoding="utf-8")
            (repo / "AGENTS.md").unlink()
            (repo / "AGENTS.md").symlink_to(outside)
            with self.assertRaises(ValueError):
                workflow_mount.unmount_workspace(repo)
            self.assertTrue((repo / "GEMINI.md").exists())
            self.assertTrue((repo / "CLAUDE.md").exists())
            self.assertTrue((repo / ".neon-astra" / "mount.json").exists())

        # P1-08: Glob characters in workspace path (pkg[1]) are escaped so sibling pkg1/AGENTS.md stays visible
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            (repo / "pkg[1]").mkdir()
            (repo / "pkg1").mkdir()
            (repo / "pkg1" / "AGENTS.md").write_text("# sibling\n", encoding="utf-8")
            workflow_mount.mount_workspace(repo / "pkg[1]", clients=["codex"], env={}, which_fn=lambda _b: None)
            st = _git_status(repo)
            self.assertIn("pkg1/", st)
            self.assertNotIn("pkg[1]", st)
            workflow_mount.unmount_workspace(repo / "pkg[1]")

        # P1-09: Double mount + unmount preserves exact bytes for whitespace-only CRLF doc and untouched info/exclude
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            orig_doc = b"\r\n\r\n"
            orig_ex = b"X\r\n\r\n\r\n"
            (repo / "AGENTS.md").write_bytes(orig_doc)
            ex_file = repo / ".git" / "info" / "exclude"
            ex_file.write_bytes(orig_ex)
            os.chmod(ex_file, 0o644)
            workflow_mount.mount_workspace(repo, clients=["codex"], env={}, which_fn=lambda _b: None)
            workflow_mount.mount_workspace(repo, clients=["codex"], env={}, which_fn=lambda _b: None)
            workflow_mount.unmount_workspace(repo)
            self.assertEqual((repo / "AGENTS.md").read_bytes(), orig_doc)
            self.assertEqual(ex_file.read_bytes(), orig_ex)
            self.assertEqual(ex_file.stat().st_mode & 0o777, 0o644)


    @unittest.skipIf(os.geteuid() == 0, "chmod 0555 does not restrict root")
    def test_readonly_unmount(self):
        require_local_git_config()
        # P1-07: unwritable .neon-astra during unmount rolls back docs & excludes
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            workflow_mount.mount_workspace(repo, clients=["codex"])
            na_dir = repo / ".neon-astra"
            os.chmod(na_dir, 0o555)
            try:
                with self.assertRaises(OSError):
                    workflow_mount.unmount_workspace(repo)
            finally:
                os.chmod(na_dir, 0o755)
            self.assertTrue((repo / "AGENTS.md").exists())
            self.assertTrue((repo / ".git" / "neon-astra-exclude").exists())
            self.assertTrue((na_dir / "mount.json").exists())

    def test_v322_r21_mount_regressions(self) -> None:
        # P0-05: unmatched pre-existing START marker must be rejected and preserve user text
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            agents = ws / "AGENTS.md"
            orig = "<!-- NEON-ASTRA-WORKFLOW:START stale -->\nkeep my secret notes\n"
            agents.write_text(orig, encoding="utf-8")
            with self.assertRaises(ValueError):
                workflow_mount.mount_workspace(ws, clients=["codex"], git_exclude=False)
            self.assertEqual(agents.read_text(encoding="utf-8"), orig)

    def test_local_config_mount_regressions(self):
        require_local_git_config()
        # P1-01: pre-existing user includeIf.gitdir:<git_dir>.path survives mount + unmount + never-mounted unmount
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git_dir = (repo / ".git").resolve()
            inc_key = workflow_mount._include_if_key(git_dir)
            user_cfg = str(repo / "user_profile.cfg")
            subprocess.run(["git", "config", "--local", "--add", inc_key, user_cfg], cwd=repo, check=True)
            # Unmount on never-mounted repo must not remove user_cfg
            workflow_mount.unmount_workspace(repo)
            vals = subprocess.check_output(["git", "config", "--local", "--get-all", inc_key], cwd=repo, text=True).splitlines()
            self.assertEqual(vals, [user_cfg])
            # Mount + unmount must preserve user_cfg
            workflow_mount.mount_workspace(repo, clients=["codex"])
            vals_m = subprocess.check_output(["git", "config", "--local", "--get-all", inc_key], cwd=repo, text=True).splitlines()
            self.assertIn(user_cfg, vals_m)
            self.assertEqual(len(vals_m), 2)
            workflow_mount.unmount_workspace(repo)
            vals_u = subprocess.check_output(["git", "config", "--local", "--get-all", inc_key], cwd=repo, text=True).splitlines()
            self.assertEqual(vals_u, [user_cfg])

        # P1-05 & P1-06: .git/config.lock fails closed and rolls back cleanly on both mount and unmount
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git_dir = (repo / ".git").resolve()
            lock = git_dir / "config.lock"
            lock.write_text("locked", encoding="utf-8")
            try:
                with self.assertRaises(OSError):
                    workflow_mount.mount_workspace(repo, clients=["claude"])
            finally:
                lock.unlink(missing_ok=True)
            self.assertFalse((git_dir / "neon-astra-exclude").exists())
            self.assertFalse((git_dir / "neon-astra-include.cfg").exists())
            self.assertFalse((repo / "CLAUDE.md").exists())

            # Now mount cleanly, then lock config during unmount
            workflow_mount.mount_workspace(repo, clients=["claude"])
            lock.write_text("locked", encoding="utf-8")
            try:
                with self.assertRaises(OSError):
                    workflow_mount.unmount_workspace(repo)
            finally:
                lock.unlink(missing_ok=True)
            # Must have rolled back docs + exclude + mount.json
            self.assertTrue((repo / "CLAUDE.md").exists())
            self.assertTrue((git_dir / "neon-astra-exclude").exists())
            self.assertTrue((git_dir / "neon-astra-include.cfg").exists())
            self.assertTrue((repo / ".neon-astra" / "mount.json").exists())

        # P1-08: default $XDG_CONFIG_HOME/git/ignore is preserved on mount
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg = root / "xdg"
            (xdg / "git").mkdir(parents=True)
            (xdg / "git" / "ignore").write_text("*.secret_global\n", encoding="utf-8")
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (repo / "foo.secret_global").write_text("x", encoding="utf-8")
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = str(xdg)
            try:
                workflow_mount.mount_workspace(repo, clients=["codex"])
                st = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True).strip()
                self.assertEqual(st, "")
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

        # P1-09: subdirectory with leading space (" app") preserves exact prefix
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            spaced = repo / " app"
            normal = repo / "app"
            spaced.mkdir()
            normal.mkdir()
            (normal / "AGENTS.md").write_text("sibling\n", encoding="utf-8")
            workflow_mount.mount_workspace(spaced, clients=["codex"])
            st = subprocess.check_output(["git", "status", "--porcelain", "-uall"], cwd=repo, text=True)
            self.assertEqual(st.splitlines(), ["?? app/AGENTS.md"])

        # P1-10: mounted doc later tracked via git add -f && git commit is NOT deleted on unmount
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            workflow_mount.mount_workspace(repo, clients=["codex"])
            subprocess.run(["git", "add", "-f", "AGENTS.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "track agents"], cwd=repo, check=True, stdout=subprocess.PIPE)
            res = workflow_mount.unmount_workspace(repo)
            self.assertIn("AGENTS.md", res["skipped_tracked_files"])
            self.assertTrue((repo / "AGENTS.md").exists())
            self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True).strip(), "")

    def test_r22_p1_01_moved_worktree_unmount_cleans_git_exclude(self) -> None:
        require_local_git_config()
        """Moving a mounted git worktree and unmounting must remove original exclude rules."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)

            wt_old = root / "feature"
            wt_new = root / "renamed"
            subprocess.run(["git", "worktree", "add", "-b", "feature", str(wt_old)], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            workflow_mount.mount_workspace(wt_old, clients=["codex"])
            subprocess.run(["git", "worktree", "move", str(wt_old), str(wt_new)], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            res = workflow_mount.unmount_workspace(wt_new)
            self.assertTrue(res["unmounted"])
            self.assertTrue(res["git_exclude_cleaned"])

            (wt_new / "AGENTS.md").write_text("New team rules\n", encoding="utf-8")
            ci = subprocess.run(["git", "check-ignore", "-v", "AGENTS.md"], cwd=wt_new, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertNotEqual(ci.returncode, 0, f"AGENTS.md should not be ignored after unmount: {ci.stdout}")

    def test_r23_p1_01_moved_worktree_no_git_exclude_remount_still_cleans_on_unmount(self) -> None:
        require_local_git_config()
        """Remounting a moved worktree with git_exclude=False must preserve prior workspace_id for unmount."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)

            wt_old = root / "feature"
            wt_new = root / "renamed"
            subprocess.run(["git", "worktree", "add", "-b", "feature", str(wt_old)], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            workflow_mount.mount_workspace(wt_old, clients=["codex"])
            subprocess.run(["git", "worktree", "move", str(wt_old), str(wt_new)], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            workflow_mount.mount_workspace(wt_new, clients=["codex"], git_exclude=False)

            res = workflow_mount.unmount_workspace(wt_new)
            self.assertTrue(res["unmounted"])
            self.assertTrue(res["git_exclude_cleaned"])

            (wt_new / "AGENTS.md").write_text("New team rules\n", encoding="utf-8")
            ci = subprocess.run(["git", "check-ignore", "-v", "AGENTS.md"], cwd=wt_new, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertNotEqual(ci.returncode, 0, f"AGENTS.md should not be ignored after unmount: {ci.stdout}")

if __name__ == "__main__":
    unittest.main()
