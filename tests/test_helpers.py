"""Isolate temporary Git repositories from operator configuration."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


def hermetic_git_env(base_env):
    env = {k: v for k, v in base_env.items() if not k.startswith("GIT_")}
    return dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")


def git_honors_local_config():
    try:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "--local", "neon.probe", "yes"], cwd=repo, check=True)
            return subprocess.check_output(["git", "config", "neon.probe"], cwd=repo).strip() == b"yes"
    except (subprocess.CalledProcessError, OSError):
        return False


def require_local_git_config():
    if not git_honors_local_config():
        raise unittest.SkipTest("Git ignores or disallows repository-local configuration")


class GitProbeTests(unittest.TestCase):
    def test_restricted_git_returns_false(self):
        for error in (subprocess.CalledProcessError(1, "git"), PermissionError()):
            with self.subTest(error=error), patch.object(subprocess, "run", side_effect=error):
                self.assertFalse(git_honors_local_config())


def setUpModule():
    unittest.enterModuleContext(patch.dict(os.environ, hermetic_git_env(os.environ), clear=True))


PASS_JSON = '{"verdict":"PASS","reason_codes":[],"findings":[],"summary":"ok"}'
PASS_REVIEW = f"echo '{PASS_JSON}'"
