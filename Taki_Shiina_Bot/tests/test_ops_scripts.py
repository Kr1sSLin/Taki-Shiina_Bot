"""Consolidated deployment, nginx, systemd preflight, and non-root migration tests."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from auth_utils import verify_password  # noqa: E402


def _load_script_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nginx = _load_script_module("patch_nginx_gamification", BACKEND / "scripts/patch_nginx_gamification.py")
setup = _load_script_module("setup_backend_config", ROOT / "scripts/setup_backend_config.py")
m = _load_script_module("migrate_taki_nonroot", ROOT / "scripts/migrate_taki_nonroot.py")
SETUP_SH = (ROOT / "scripts/setup-backend.sh").read_text(encoding="utf-8")


def _find_working_bash() -> str | None:
    candidates = []
    if os.name == "nt":
        candidates.append("C:/Program Files/Git/bin/bash.exe")
    which_bash = shutil.which("bash")
    if which_bash:
        candidates.append(which_bash)
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            try:
                probe = subprocess.run([candidate, "-c", "true"], capture_output=True, timeout=5)
                if probe.returncode == 0:
                    return candidate
            except OSError:
                continue
    return None


BASH = _find_working_bash()


class NginxPatchTest(unittest.TestCase):
    """Generated admin locations stay private, including existing snippet upgrades."""

    def test_missing_nginx_fails_validation(self):
        with patch.object(nginx.subprocess, "run", side_effect=FileNotFoundError):
            self.assertFalse(nginx.check_nginx("missing-nginx"))

    def test_http_include_does_not_skip_tls_server(self):
        with tempfile.TemporaryDirectory() as directory:
            snippet = Path(directory) / "snippet.conf"
            config = Path(directory) / "site.conf"
            config.write_text(
                "server {\n listen 80;\n server_name example.test;\n include " + str(snippet) + ";\n}\n"
                "server {\n listen 443 ssl;\n server_name example.test;\n}\n",
                encoding="utf-8",
            )
            argv = ["patch", "--domain", "example.test", "--conf", str(config), "--snippet-path", str(snippet)]
            with patch("sys.argv", argv), patch.object(nginx, "check_nginx", return_value=True), patch.object(nginx, "reload_nginx"):
                self.assertEqual(nginx.main(), 0)
            lines = config.read_text(encoding="utf-8").splitlines()
            begin, end = nginx.pick_server_block(lines, nginx.server_blocks(lines), "example.test")
            self.assertIn("include " + str(snippet), "\n".join(lines[begin : end + 1]))

    def test_admin_is_denied_not_proxied(self):
        admin = next(line for line in nginx.snippet_content(8001).splitlines() if "/admin/" in line)
        self.assertIn("location ^~ /api/v1/admin/", admin)
        self.assertIn("deny all", admin)
        self.assertNotIn("proxy_pass", admin)

    def test_existing_snippet_is_updated(self):
        self._existing_snippet(check_ok=True)

    def test_failed_validation_restores_existing_snippet(self):
        self._existing_snippet(check_ok=False)

    def _existing_snippet(self, check_ok):
        with tempfile.TemporaryDirectory() as directory:
            snippet = Path(directory) / "snippet.conf"
            config = Path(directory) / "site.conf"
            original_snippet = "location /api/v1/admin/ { proxy_pass http://127.0.0.1:8001; }\n"
            original_config = "server {\n listen 443 ssl;\n server_name example.test;\n include " + str(snippet) + ";\n}\n"
            snippet.write_text(original_snippet, encoding="utf-8")
            config.write_text(original_config, encoding="utf-8")
            argv = ["patch", "--domain", "example.test", "--conf", str(config), "--snippet-path", str(snippet)]
            with patch("sys.argv", argv), patch.object(nginx, "check_nginx", return_value=check_ok), patch.object(nginx, "reload_nginx") as reload:
                self.assertEqual(nginx.main(), 0 if check_ok else 1)
                self.assertEqual(reload.call_count, 1 if check_ok else 0)
            self.assertEqual(config.read_text(encoding="utf-8"), original_config)
            self.assertEqual(snippet.read_text(encoding="utf-8"), nginx.snippet_content(8001) if check_ok else original_snippet)


class ConfigurationTests(unittest.TestCase):
    """Deployment regressions; all fixtures live in temporary directories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = Path(self.tmp.name)
        self.env = self.backend / ".env"
        (self.backend / ".env.example").write_bytes((ROOT / "Taki_Shiina_Bot/.env.example").read_bytes())
        self.env.write_text(
            "# custom settings\nAUTH_USERNAME=operator\nAUTH_PASSWORD=secret'with#symbols\nDEEPSEEK_API_KEY=test-key\nCUSTOM_FLAG=keep-me\n",
            encoding="utf-8",
        )

    def run_config(self):
        return setup.configure(self.backend, interactive=False)

    def encrypted_fixture(self, key):
        nonce = b"x" * 12
        payload = {
            "ver": 1,
            "alg": "AESGCM",
            "nonce": base64.urlsafe_b64encode(nonce).decode(),
            "ciphertext": base64.urlsafe_b64encode(AESGCM(key).encrypt(nonce, b"{}", None)).decode(),
        }
        path = self.backend / "chat_history.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_config_hashes_password_and_preserves_custom_values(self):
        values = self.run_config()
        self.assertTrue(verify_password("secret'with#symbols", values["AUTH_PASSWORD_SALT"], values["AUTH_PASSWORD_HASH"]))
        self.assertEqual(values["AUTH_PASSWORD"], "")
        self.assertEqual(values["CUSTOM_FLAG"], "keep-me")
        self.assertEqual(len(base64.urlsafe_b64decode(values["DATA_ENC_KEY"])), 32)
        self.assertEqual(values["GEMINI_API_KEY"], "")
        self.assertEqual(dotenv_values(self.env)["AUTH_PASSWORD_HASH"], values["AUTH_PASSWORD_HASH"])
        self.assertEqual(len(list(self.backend.glob(".env.bak.*"))), 1)

    def test_rerun_preserves_secrets_and_file_bytes(self):
        first = self.run_config()
        before = self.env.read_bytes()
        self.assertEqual(first, self.run_config())
        self.assertEqual(before, self.env.read_bytes())
        self.assertEqual(len(list(self.backend.glob(".env.bak.*"))), 1)

    def test_missing_key_with_encrypted_data_never_rotates(self):
        self.encrypted_fixture(b"k" * 32)
        before = self.env.read_bytes()
        with self.assertRaisesRegex(ValueError, "已有加密数据"):
            self.run_config()
        self.assertEqual(before, self.env.read_bytes())

    def test_wrong_key_refused_without_changing_data_or_config(self):
        values = self.run_config()
        data = self.encrypted_fixture(b"z" * 32)
        before = self.env.read_bytes(), data.read_bytes()
        with self.assertRaisesRegex(ValueError, "无法解密"):
            self.run_config()
        self.assertEqual(before, (self.env.read_bytes(), data.read_bytes()))
        data.unlink()
        self.encrypted_fixture(base64.urlsafe_b64decode(values["DATA_ENC_KEY"]))
        self.assertEqual(values, self.run_config())

    def test_noninteractive_missing_api_key_does_not_write(self):
        self.env.write_text("AUTH_USERNAME=operator\n", encoding="utf-8")
        before = self.env.read_bytes()
        with self.assertRaisesRegex(ValueError, "DEEPSEEK_API_KEY"):
            self.run_config()
        self.assertEqual(before, self.env.read_bytes())

    def test_first_install_prompts_and_hashes_password(self):
        self.env.unlink()
        with patch.object(setup, "ask", side_effect=["new-admin", "test-key", "new-password-123", "new-password-123"]):
            values = setup.configure(self.backend, interactive=True)
        self.assertTrue(verify_password("new-password-123", values["AUTH_PASSWORD_SALT"], values["AUTH_PASSWORD_HASH"]))
        self.assertFalse(list(self.backend.glob(".env.bak.*")))

    def test_invalid_port_and_partial_hash_leave_original_untouched(self):
        for extra in ("BOT_UNIFIED_PORT=80", "AUTH_PASSWORD_HASH=existing-hash", "BOT_UNIFIED_PORT=oops"):
            with self.subTest(extra=extra):
                self.env.write_text(
                    f"AUTH_USERNAME=operator\nDEEPSEEK_API_KEY=test-key\nAUTH_PASSWORD=test-password\n{extra}\n",
                    encoding="utf-8",
                )
                before = self.env.read_bytes()
                with self.assertRaises(ValueError):
                    self.run_config()
                self.assertEqual(before, self.env.read_bytes())

    def test_shell_expressions_are_preserved_without_execution(self):
        with self.env.open("a", encoding="utf-8") as stream:
            stream.write("CUSTOM_SHELL='$(touch never-execute)'\n")
        values = self.run_config()
        self.assertEqual(values["CUSTOM_SHELL"], "$(touch never-execute)")
        self.assertFalse((self.backend / "never-execute").exists())


@unittest.skipUnless(BASH, "Bash is required")
class ServiceTests(unittest.TestCase):
    """Run service argument parsing and ownership checks in Bash, without systemd writes."""

    def run_bash(self, source, *args):
        return subprocess.run(
            [BASH, "-c", source, "test", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def parse(self, *args):
        prefix = SETUP_SH.split("[[ $(uname -s) == Linux ]]")[0]
        return self.run_bash(prefix + '\nprintf "%s" "$SERVICE_UNIT"\n', *args)

    def test_default_and_custom_names(self):
        for args, expected in [
            ((), "tks-backend.service"),
            (("--service-name", "tks-backend-dev"), "tks-backend-dev.service"),
            (("--service-name", "tks-backend-dev.service"), "tks-backend-dev.service"),
        ]:
            with self.subTest(args=args):
                result = self.parse(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)

    def test_invalid_names_and_missing_argument(self):
        for name in ("../prod", "-prod", "a b", "a@b", "a%b", "a;b", "", "a" * 81):
            with self.subTest(name=name):
                self.assertNotEqual(self.parse("--service-name", name).returncode, 0)
        self.assertNotEqual(self.parse("--service-name").returncode, 0)

    def test_existing_service_ownership(self):
        block = SETUP_SH.split("# Check ownership before")[1].split("as_user test -w")[0]
        block = block[block.index("UNIT_PATH=") :]
        prelude = r'''
set -Eeuo pipefail
die() { echo "$*" >&2; exit 1; }
SERVICE_UNIT=tks-backend-dev.service
BACKEND=/srv/tks-dev/Taki_Shiina_Bot
as_root() {
    case "$1" in
        systemctl) printf '%s' "$FRAGMENT" ;;
        grep)
            case "$3" in
                '# Managed by TKS scripts/setup-backend.sh') [[ $MANAGED == yes ]] ;;
                "WorkingDirectory=$BACKEND") [[ $SAME_DIRECTORY == yes ]] ;;
                *) return 1 ;;
            esac ;;
        *) return 1 ;;
    esac
}
FRAGMENT=$1
MANAGED=$2
SAME_DIRECTORY=$3
'''
        for fragment, managed, same, allowed in [
            ("", "no", "no", True),
            ("/etc/systemd/system/tks-backend-dev.service", "yes", "yes", True),
            ("/etc/systemd/system/tks-backend-dev.service", "yes", "no", False),
            ("/etc/systemd/system/tks-backend-dev.service", "no", "yes", False),
            ("/usr/lib/systemd/system/tks-backend-dev.service", "yes", "yes", False),
            ("/dev/null", "yes", "yes", False),
        ]:
            with self.subTest(fragment=fragment, managed=managed, same=same):
                result = self.run_bash(prelude + block, fragment, managed, same)
                self.assertEqual(result.returncode == 0, allowed, result.stderr)


class PureContractTests(unittest.TestCase):
    def test_upgrade_paths_change_but_other_settings_survive(self):
        before = (
            f"[Service]\nWorkingDirectory={m.OLD}\nExecStart=\n"
            f"ExecStart={m.OLD}/.venv/bin/python -m uvicorn app:app --port 8080\n"
            f"Environment=BOT_DATA_DIR={m.SOURCE}\nRestart=on-failure\n"
        )
        after = m.migrate_unit(before)
        self.assertNotIn(str(m.OLD), after)
        self.assertIn(f"ExecStart={m.NEW}/.venv/bin/python", after)
        self.assertIn(f"Environment=BOT_DATA_DIR={m.SOURCE}", after)
        self.assertIn("Restart=on-failure", after)

    def test_unknown_upgrade_layout_rejected(self):
        with self.assertRaises(ValueError):
            m.migrate_unit("[Service]\nExecStart=/other/python app.py\n")

    def test_only_exact_package_pins_accepted(self):
        self.assertEqual(m.pinned_requirements("# snapshot\nfastapi==1.2\npip==26.0\n"), "fastapi==1.2\npip==26.0\n")
        for invalid in ("", "-e /local/project", "x @ https://example.test/x.whl", "x>=1", "--index-url https://example.test"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                m.pinned_requirements(invalid)

    def test_existing_refresh_writer_supports_symlink(self):
        source = ROOT / "Taki_Shiina_Bot/services/auth_store.py"
        m.check_token_writer(source.read_text(encoding="utf-8"))

    def test_atomic_replace_writer_needs_a_different_layout(self):
        with self.assertRaises(ValueError):
            m.check_token_writer('class RefreshTokenStore:\n def _save(self, data):\n  os.replace("temp", self.path)\n')


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.paths = {name: root / name.lower() for name in ("OLD", "SOURCE", "NEW", "DATA", "CONFIG", "STATE")}
        self.patches = patch.multiple(m, **self.paths)
        self.patches.start()
        for name in ("OLD", "SOURCE", "STATE"):
            self.paths[name].mkdir()
        self.units = root / "units"
        self.units.mkdir()

        def drop(service, name):
            directory = self.units / service
            directory.mkdir(exist_ok=True)
            return directory / name

        self.drop = patch.object(m, "drop", side_effect=drop)
        self.drop.start()

    def tearDown(self):
        self.drop.stop()
        self.patches.stop()
        self.temp.cleanup()

    def make_link(self, link, target):
        try:
            link.symlink_to(target)
        except OSError as error:
            self.skipTest(f"Host cannot create fixture symlinks: {error}")

    def test_data_inventory_preserves_tokens_images_and_sqlite_sidecars(self):
        (m.SOURCE / ".env").write_text("fixture-key=not-a-real-secret")
        (m.SOURCE / "refresh_tokens.json").write_text('{"tokens":[{"tokenHash":"fixture"}]}')
        (m.SOURCE / "foundation.sqlite3-wal").write_bytes(b"fixture-wal")
        images = m.SOURCE / "images"
        images.mkdir()
        (images / "original.bin").write_bytes(b"fixture-image")
        (m.SOURCE / ".venv").mkdir()
        (m.SOURCE / ".venv/irrelevant").write_text("tooling")
        copied = m.copy_payload(m.SOURCE, m.DATA)
        self.assertNotIn(".env", copied)
        self.assertFalse((m.DATA / ".venv").exists())
        self.assertEqual((m.DATA / "refresh_tokens.json").read_bytes(), (m.SOURCE / "refresh_tokens.json").read_bytes())
        self.assertEqual((m.DATA / "foundation.sqlite3-wal").read_bytes(), b"fixture-wal")
        self.assertEqual((m.DATA / "images/original.bin").read_bytes(), b"fixture-image")

    def test_release_excludes_old_venv_and_private_links(self):
        backend = m.OLD / "Taki_Shiina_Bot"
        backend.mkdir()
        (backend / "main.py").write_text("# fixture")
        (backend / ".env").write_text("not copied")
        (backend / "refresh_tokens.json").write_text("not copied from release")
        (m.OLD / ".venv").mkdir()
        m.copy_payload(m.OLD, m.NEW)
        self.assertTrue((m.NEW / "Taki_Shiina_Bot/main.py").exists())
        self.assertFalse((m.NEW / "Taki_Shiina_Bot/.env").exists())
        self.assertFalse((m.NEW / "Taki_Shiina_Bot/refresh_tokens.json").exists())

    def test_internal_data_links_rebased_and_remain_usable(self):
        (m.SOURCE / "actual.json").write_text("fixture")
        self.make_link(m.SOURCE / "alias.json", m.SOURCE / "actual.json")
        m.copy_payload(m.SOURCE, m.DATA)
        self.assertEqual((m.DATA / "alias.json").resolve(), m.DATA / "actual.json")
        self.assertEqual((m.DATA / "alias.json").read_text(), "fixture")

    def test_mapping_of_absolute_old_data_link(self):
        with patch.object(type(m.SOURCE), "resolve", return_value=m.SOURCE / "actual.json"):
            self.assertEqual(m.mapped_link(m.SOURCE / "alias.json"), m.DATA / "actual.json")

    def test_no_overwrite_of_foreign_dropins(self):
        path = m.drop("taki-auth", m.USER_DROP)
        path.write_text("# someone else\nUser=another\n")
        with self.assertRaises(RuntimeError):
            m.write_drop("taki-auth", m.USER_DROP, m.MARKER + "[Service]\nUser=taki\n")
        with self.assertRaises(RuntimeError):
            m.remove_owned("taki-auth", m.USER_DROP)
        self.assertIn("User=another", path.read_text())

    def test_post_commit_rollback_keeps_latest_data(self):
        backend = m.OLD / "Taki_Shiina_Bot"
        backend.mkdir()
        m.CONFIG.write_text("fixture-config")
        m.DATA.mkdir()
        latest = m.DATA / "refresh_tokens.json"
        latest.write_text("latest-token-state")
        m.save("applied")
        for service in m.SERVICES:
            (m.STATE / f"{service}.90.original").write_text("[Service]\n# original\n")
            m.write_drop(service, m.USER_DROP, m.MARKER + "[Service]\nUser=taki\n")
        with patch.object(m, "run", return_value="") as run, patch.object(m, "health") as health, patch.object(m, "replace_link") as links:
            m.rollback()
        self.assertEqual(m.phase(), "rolled-back")
        self.assertEqual(latest.read_text(), "latest-token-state")
        self.assertIn((backend / "refresh_tokens.json", latest), [call.args for call in links.call_args_list])
        for service in m.SERVICES:
            self.assertIn(str(m.DATA), m.drop(service, m.DATA_DROP).read_text())
            self.assertFalse(m.drop(service, m.USER_DROP).exists())
            self.assertIn("# original", m.drop(service, "90-tks-controlled-upgrade.conf").read_text())
        health.assert_called_once_with(0)
        self.assertIn(("systemctl", "stop", *m.SERVICES), [x.args for x in run.call_args_list])

    def test_failed_nonroot_health_rolls_back_without_losing_a_new_write(self):
        m.CONFIG.write_text("same-config")
        (m.SOURCE / ".env").write_text("same-config")
        (m.SOURCE / "refresh_tokens.json").write_text("old-token-state")
        m.save("prepared")
        for service in m.SERVICES:
            original = "[Service]\n# original\n"
            (m.STATE / f"{service}.90.original").write_text(original)
            (m.STATE / f"{service}.90.new").write_text("[Service]\n# migrated\n")
            m.drop(service, "90-tks-controlled-upgrade.conf").write_text(original)

        def health(uid):
            if uid == 1234:
                (m.DATA / "refresh_tokens.json").write_text("new-write-before-failure")
                raise RuntimeError("fixture application failure")

        def prop(service, name):
            return {"MainPID": "0", "ActiveState": "inactive"}[name]

        with patch.object(m, "original_preflight"), patch.object(m, "account", return_value=(1234, 1234)), \
             patch.object(m, "secure_tree"), patch.object(m, "run", return_value=""), \
             patch.object(m, "prop", side_effect=prop), patch.object(m, "health", side_effect=health), \
             patch.object(m, "replace_link"), self.assertRaisesRegex(RuntimeError, "fixture application failure"):
            m.apply()
        self.assertEqual(m.phase(), "rolled-back")
        self.assertEqual((m.DATA / "refresh_tokens.json").read_text(), "new-write-before-failure")
        self.assertEqual((m.SOURCE / "refresh_tokens.json").read_text(), "old-token-state")
        for service in m.SERVICES:
            self.assertIn(str(m.DATA), m.drop(service, m.DATA_DROP).read_text())
            self.assertFalse(m.drop(service, m.USER_DROP).exists())

    def test_pre_commit_recovery_does_not_switch_to_partial_data(self):
        m.save("copying")
        with patch.object(m, "run", return_value=""), patch.object(m, "health"), patch.object(m, "data_cutover") as cutover:
            m.rollback()
        cutover.assert_not_called()
        self.assertEqual(m.phase(), "aborted-before-cutover")
        for service in m.SERVICES:
            self.assertFalse(m.drop(service, m.DATA_DROP).exists())


if __name__ == "__main__":
    unittest.main()
