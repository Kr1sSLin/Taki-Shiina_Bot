"""Standalone stdlib-only tests for scripts/privacy_check.py."""

import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "privacy_check.py"
spec = importlib.util.spec_from_file_location("privacy_check", SCRIPT)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class PrivacyCheckTests(unittest.TestCase):
    def test_private_paths_and_examples(self):
        for path in [
            ".env",
            "app/.env.production",
            "app/x.json.bak.123.enc",
            ".claude/settings.local.json",
            "app/keystore.properties",
            "TKS_Bot_Linux/.e2e/data/tks.db",
            "app/credentials.enc",
            "app/__pycache__/module.cpython-312.pyc",
            "legacy.pyo",
        ]:
            with self.subTest(path=path):
                self.assertTrue(checker.private_path(path))
        for path in ["app/.env.example", "app/.env.production.example", "src/auth.py"]:
            self.assertFalse(checker.private_path(path))

    def test_sensitive_signatures_without_exposing_values(self):
        marker = b"-----BEGIN " + b"PRIVATE KEY-----"
        self.assertIn(("private-key", 2), checker.content_findings(b"header\n" + marker))
        token = b"ghp_" + b"a1" * 20
        self.assertIn(("provider-key", 1), checker.content_findings(token))

        linux_personal = b"output: /home/" + b"administrator/Desktop/Release\n"
        self.assertIn(("personal-linux-path", 1), checker.content_findings(linux_personal))
        for generic in (b"/home/user/app", b"/home/x/a.png", b"/home/tks/data", b"/home/tks-dev/data"):
            self.assertEqual([], checker.content_findings(generic))

        root_path = b"OLD = '/ro" + b"ot/taki-releases/v1'\n"
        self.assertIn(("root-home-path", 1), checker.content_findings(root_path))
        self.assertEqual([], checker.content_findings(b"https://example.com/root/index.html"))

        default_pw = b"TKS_ANDROID_KEYSTORE_PASS=" + b"123" + b"456\n"
        self.assertIn(("default-credential", 1), checker.content_findings(default_pw))
        default_jks = b"keystore=" + b"~/" + b"1.jks\n"
        self.assertIn(("default-credential", 1), checker.content_findings(default_jks))

    def test_checks_index_even_when_working_copy_has_been_cleaned(self):
        with tempfile.TemporaryDirectory() as folder:

            def git(*args):
                subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)

            git("init", "-q")
            path = pathlib.Path(folder) / "config.txt"
            secret = "ghp_" + "a1" * 20
            path.write_text(secret)
            git("add", "config.txt")
            path.write_text("clean unstaged text")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--staged"], cwd=folder, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("provider-key", result.stdout)
            self.assertNotIn(secret, result.stdout)
            git("add", "config.txt")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--staged"], cwd=folder, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_worktree_mode_scans_non_git_directory_directly(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            (root / "clean.md").write_text("hello world\n", encoding="utf-8")
            clean_run = subprocess.run(
                [sys.executable, str(SCRIPT), "--worktree", str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(clean_run.returncode, 0, clean_run.stdout + clean_run.stderr)

            bad_file = root / "deploy.sh"
            bad_file.write_text("cd /ro" + "ot/taki-releases/r1\n", encoding="utf-8")
            dirty_run = subprocess.run(
                [sys.executable, str(SCRIPT), "--worktree", str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(dirty_run.returncode, 1)
            self.assertIn("root-home-path", dirty_run.stdout)


if __name__ == "__main__":
    unittest.main()
