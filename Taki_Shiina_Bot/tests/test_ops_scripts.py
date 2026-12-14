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

from core.auth_utils import verify_password  # noqa: E402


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
        source = ROOT / "Taki_Shiina_Bot/services/security/auth_store.py"
        m.check_token_writer(source.read_text(encoding="utf-8"))

    def test_atomic_replace_writer_needs_a_different_layout(self):
        with self.assertRaises(ValueError):
            m.check_token_writer('class RefreshTokenStore:\n def _save(self, data):\n  os.replace("temp", self.path)\n')

    def test_legacy_direct_writer_and_misused_realpath_replace(self):
        m.check_token_writer('class RefreshTokenStore:\n def _save(self, data):\n  open(self.path, "w")\n')
        with self.assertRaises(ValueError):
            m.check_token_writer(
                'class RefreshTokenStore:\n'
                ' def _save(self, data):\n'
                '  target = os.path.realpath(self.path)\n'
                '  os.replace("temp", self.path)\n'
            )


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
        (backend / "entrypoints").mkdir()
        (backend / "entrypoints/main.py").write_text("# fixture")
        (backend / ".env").write_text("not copied")
        (backend / "refresh_tokens.json").write_text("not copied from release")
        (m.OLD / ".venv").mkdir()
        m.copy_payload(m.OLD, m.NEW)
        self.assertTrue((m.NEW / "Taki_Shiina_Bot/entrypoints/main.py").exists())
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


class MeasureRniTests(unittest.TestCase):
    """Synthetic-repo unit tests for scripts/measure_rni.py (no real-repo W_hyg coupling)."""

    SCRIPT = ROOT / "scripts/measure_rni.py"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.rni_mod = _load_script_module("measure_rni", self.SCRIPT)

    def _write(self, rel: str, content: str) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def test_cc_and_nesting_depth_counts_and_exclusions(self):
        branches = "\n".join(f"    if x == {i}:\n        total += {i}" for i in range(36))
        self._write(
            "Taki_Shiina_Bot/complex_mod.py",
            (
                "def high_cc(x: int) -> int:\n"
                "    total = 0\n"
                f"{branches}\n"
                "    vals = [i for i in range(x) if i > 0]\n"
                "    assert total >= 0\n"
                "    return total + (1 if x and vals else 0)\n\n"
                "def deep_flow(flag: bool, items: list[int]) -> int:\n"
                "    def inner_helper(v: int) -> int:\n"
                "        if v > 0:\n"
                "            if v > 1:\n"
                "                return v\n"
                "        return 0\n"
                "    if flag:\n"
                "        for item in items:\n"
                "            while item > 0:\n"
                "                try:\n"
                "                    with open('x') as fh:\n"
                "                        if fh:\n"
                "                            return inner_helper(item)\n"
                "                except ValueError:\n"
                "                    break\n"
                "    return 0\n"
            ),
        )
        # Excluded scopes must not affect D1
        ignored_branches = "\n".join(f"    if v == {i}:\n        return {i}" for i in range(60))
        self._write("Taki_Shiina_Bot/tests/test_ignored.py", f"def giant(v):\n{ignored_branches}\n    return 0\n")
        self._write("Taki_Shiina_Bot/scripts/ignored_tool.py", f"def giant(v):\n{ignored_branches}\n    return 0\n")

        report = self.rni_mod.measure_rni(self.repo)
        gm = report["gate_metrics"]
        d1 = report["dimensions"]["D1"]
        # high_cc: 1 + 36(if) + 2(comp+if) + 1(assert) + 1(IfExp) + 1(BoolOp) = 42
        self.assertEqual(gm["c_max"], 42)
        self.assertEqual(gm["cc_gt_35_count"], 1)
        self.assertEqual(gm["cc_gt_35_functions"][0]["qualname"], "high_cc")
        self.assertEqual(gm["depth_ge_6_count"], 1)
        self.assertEqual(gm["depth_ge_6_functions"][0]["qualname"], "deep_flow")
        self.assertEqual(gm["depth_ge_6_functions"][0]["depth"], 6)
        self.assertEqual(d1["score"], min(100, round(0.35 * 42 + 1.50 * 1)))

    def test_hygiene_syntax_warning_and_install_cmd_and_d6_ratios(self):
        self._write(
            "Taki_Shiina_Bot/typed_mod.py",
            (
                "class Demo:\n"
                "    def method(self, a: int, b, *args: str, **kwargs):\n"
                "        try:\n"
                "            return a + b\n"
                "        except ValueError:\n"
                "            return 0\n"
                "        except Exception:\n"
                "            return -1\n"
                "        except:\n"
                "            return -2\n"
            ),
        )
        self._write("Taki_Shiina_Bot/warn_mod.py", 'PATTERN = "\\s+"\n')
        self._write("scripts/warn_script.py", 'TOKEN = "\\d+"\n')
        self._write("install.cmd", "@echo off\n")

        report = self.rni_mod.measure_rni(self.repo)
        d6 = report["dimensions"]["D6"]
        gm = report["gate_metrics"]
        # Params excluding self: a(typed), b(untyped), args(typed), kwargs(untyped) => 50% untyped / 50% typed
        self.assertEqual(d6["inputs"]["U_arg"], 50.0)
        self.assertEqual(gm["typed_arg_ratio"], 50.0)
        # Excepts: ValueError (narrow), Exception (broad), bare except (broad) => 2/3 = 66.67%
        self.assertAlmostEqual(gm["broad_except_ratio"], 66.67, places=2)
        self.assertEqual(gm["w_hyg"], 3)
        self.assertTrue(d6["inputs"]["install_cmd_present"])
        self.assertEqual(len(d6["inputs"]["syntax_warning_files"]), 2)
        self.assertEqual(d6["score"], min(100, round(0.50 * 50.0 + 0.40 * (200.0 / 3.0) + 1.5 * 3)))

        # Removing install.cmd and fixing SyntaxWarning in scripts reduces W_hyg to 1
        (self.repo / "install.cmd").unlink()
        self._write("scripts/warn_script.py", 'TOKEN = r"\\d+"\n')
        report_after = self.rni_mod.measure_rni(self.repo)
        self.assertEqual(report_after["gate_metrics"]["w_hyg"], 1)
        self.assertLess(report_after["dimensions"]["D6"]["score"], d6["score"])

    def test_d2_d3_d4_d5_contracts_release_exclusion_and_scc(self):
        # D2: Linux CSS >= 1000 lines marked static_style_exempt; src/selftest excluded
        css_lines = "\n".join(f".c{i} {{ color: #000; }}" for i in range(1005)) + "\n"
        self._write("TKS_Bot_Linux/src/renderer/src/styles/app.css", css_lines)
        self._write("TKS_Bot_Linux/src/selftest/ignored.ts", "\n".join(f"const x{i} = {i};" for i in range(1100)) + "\n")
        # D3 + D5: ws_api, http_api, interaction_handler, cyclic modules a <-> b, embedded selftests
        self._write(
            "Taki_Shiina_Bot/entrypoints/ws_api.py",
            "import a\nfrom services import helper\nasync def _process_buffered_messages(uid: str):\n    return uid\n"
            + "\n".join(f"V_{i} = {i}" for i in range(496)) + "\n",
        )
        self._write("Taki_Shiina_Bot/entrypoints/http_api.py", "import helper\nasync def _chat_turn(x: int):\n    return x\n")
        self._write(
            "Taki_Shiina_Bot/services/gamification/interaction_handler.py",
            "class InteractionHandler:\n    async def _send(self):\n        await self.append_timeline([])\n",
        )
        self._write("Taki_Shiina_Bot/services/helper.py", "X = 1\n")
        dup_block = "\n".join(f"line_{i} = {i} + 1" for i in range(6)) + "\n"
        self._write("Taki_Shiina_Bot/a.py", f"import b\n{dup_block}")
        self._write("Taki_Shiina_Bot/b.py", f"import a\n{dup_block}")
        self._write("TKS_Bot_Linux/src/main/selftest.ts", "export const ok = true;\n")
        self._write("TKS_Bot_Windows/TKSDesktop/Diagnostics/SelfTestHost.cs", "class SelfTestHost {}\n")
        self._write("TKS_Bot_Windows/TKSDesktop/TKSDesktop.csproj", "<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n")

        report = self.rni_mod.measure_rni(self.repo)
        gm = report["gate_metrics"]
        d3 = report["dimensions"]["D3"]["inputs"]
        d4 = report["dimensions"]["D4"]["inputs"]
        d5 = report["dimensions"]["D5"]

        self.assertEqual([f["file"] for f in gm["f_ge_1000_files"]], ["TKS_Bot_Linux/src/renderer/src/styles/app.css"])
        self.assertTrue(gm["f_ge_1000_files"][0]["static_style_exempt"])
        self.assertEqual(len(gm["static_style_exempt_files"]), 1)
        self.assertEqual(gm["ws_api_lines"], 500)
        self.assertEqual(d3["L_dual"], 3)
        self.assertEqual(d3["S_embed"], 2)
        self.assertEqual(d3["N_scc"], 1)
        self.assertEqual(d4["V_env"], 3)
        self.assertEqual(d4["M_sync"], 4)
        self.assertGreater(d4["R_dup_mean"], 0.0)
        expected_exposure = 22 * 0.5 + 13 * (3 / 1000.0)
        self.assertEqual(d5["score"], min(100, round(78.5 * expected_exposure / 58.0)))

        # Verify closed-form RNI aggregation
        dims = report["dimensions"]
        expected_rni = round(
            0.20 * dims["D1"]["score"]
            + 0.18 * dims["D2"]["score"]
            + 0.22 * dims["D3"]["score"]
            + 0.15 * dims["D4"]["score"]
            + 0.15 * dims["D5"]["score"]
            + 0.10 * dims["D6"]["score"],
            2,
        )
        self.assertEqual(report["rni"], expected_rni)

        # Excluding SelfTestHost.cs in Release + adding contract checker reduces S_embed and M_sync
        self._write(
            "TKS_Bot_Windows/TKSDesktop/TKSDesktop.csproj",
            (
                '<Project Sdk="Microsoft.NET.Sdk">\n'
                '  <ItemGroup Condition="\'$(Configuration)\' == \'Release\'">\n'
                '    <Compile Remove="Diagnostics\\SelfTestHost.cs" />\n'
                "  </ItemGroup>\n"
                "</Project>\n"
            ),
        )
        self._write("scripts/check_cross_platform_contracts.py", "print('ok')\n")
        report_after = self.rni_mod.measure_rni(self.repo)
        self.assertEqual(report_after["dimensions"]["D3"]["inputs"]["S_embed"], 1)
        self.assertEqual(report_after["dimensions"]["D4"]["inputs"]["M_sync"], 1)

    def test_cli_json_explain_and_assert_max_rni(self):
        self._write("Taki_Shiina_Bot/sample.py", "def add(x: int, y: int) -> int:\n    return x + y\n")

        json_run = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--root", str(self.repo), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(json_run.returncode, 0, json_run.stderr)
        payload = json.loads(json_run.stdout)
        for key in ("rni", "dimensions", "gate_metrics", "subprojects", "frozen_rules"):
            self.assertIn(key, payload)
        self.assertEqual(set(payload["dimensions"].keys()), {"D1", "D2", "D3", "D4", "D5", "D6"})
        required_gate_keys = {
            "c_max", "cc_gt_35_count", "cc_gt_35_functions", "depth_ge_6_count", "depth_ge_6_functions",
            "ws_api_lines", "ws_api_fanout", "http_api_lines", "http_api_fanout", "reliable_chat_store_lines",
            "typed_arg_ratio", "broad_except_ratio", "f_ge_1000_files", "static_style_exempt_files", "w_hyg",
        }
        self.assertTrue(required_gate_keys.issubset(payload["gate_metrics"].keys()))

        explain_run = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--root", str(self.repo), "--explain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(explain_run.returncode, 0, explain_run.stderr)
        for token in ("RNI", "D1", "D2", "D3", "D4", "D5", "D6", "gate_metrics"):
            self.assertIn(token, explain_run.stdout)

        actual_rni = payload["rni"]
        pass_run = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--root", str(self.repo), "--assert-max-rni", f"{actual_rni:.2f}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(pass_run.returncode, 0, pass_run.stderr)

        fail_run = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--root", str(self.repo), "--assert-max-rni", f"{max(0.0, actual_rni - 0.01):.2f}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(fail_run.returncode, 1)
        self.assertIn("exceeded", fail_run.stderr.lower())


class CrossPlatformContractsTests(unittest.TestCase):
    """Positive and fault-injection tests for scripts/check_cross_platform_contracts.py."""

    SCRIPT = ROOT / "scripts/check_cross_platform_contracts.py"
    EXPECTED_CHECK_IDS = (
        "heartbeat_interval_ms",
        "streaming_timeout_ms",
        "image_budget",
        "cursor_reset_code",
        "history_separator",
        "notification_ids",
        "recovery_actions",
        "reconnect_send_policy",
        "http_long_timeouts_ms",
    )
    AUTHORITATIVE_FILES = (
        "design/foundation-protocol-samples.json",
        "design/foundation-contracts.md",
        "Taki_Shiina_Bot/api/ws/connection_manager.py",
        "Taki_Shiina_Bot/api/ws/chat_ws_router.py",
        "Taki_Shiina_Bot/core/config.py",
        "Taki_Shiina_Bot/services/chat/vision_limits.py",
        "Taki_Shiina_Bot/services/chat/text_generation.py",
        "Taki_Shiina_Bot/api/v1/history_media.py",
        "Taki_Shiina_Bot/services/application_service.py",
        "Taki_Shiina_Bot/services/chat/input_budget.py",
        "Taki_Shiina_Bot/services/gamification/interaction_handler.py",
        "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/ws/OkHttpBotWebSocketClient.kt",
        "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/InteractionTimeoutInterceptor.kt",
        "TKS_Bot_Android/core/push/src/main/java/com/krisslin/androidaiassistant/core/push/AppNotifier.kt",
        "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatSessionCoordinator.kt",
        "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatImageAttachmentManager.kt",
        "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatTimelineSynchronizer.kt",
        "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatModels.kt",
        "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatErrorPolicy.kt",
        "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/OutboundMessageQueue.kt",
        "TKS_Bot_Linux/src/shared/levels.ts",
        "TKS_Bot_Linux/src/main/core/gamification/gamification-service.ts",
        "TKS_Bot_Linux/src/main/core/chat/chat-service.ts",
        "TKS_Bot_Linux/mock-server/server.mjs",
        "TKS_Bot_Linux/src/main/core/push/notification-service.ts",
        "TKS_Bot_Linux/src/shared/errors.ts",
        "TKS_Bot_Windows/TKSDesktop/Contracts/ProtocolConstants.cs",
        "TKS_Bot_Windows/TKSDesktop/Core/Services/GamificationService.cs",
        "TKS_Bot_Windows/TKSDesktop/Core/Network/TransportPortAdapters.cs",
        "TKS_Bot_Windows/TKSDesktop/Core/Services/Sync/SyncService.cs",
        "TKS_Bot_Windows/TKSDesktop/Platform/Notification/SemanticNotificationId.cs",
    )

    def setUp(self):
        self.mod = _load_script_module("check_cross_platform_contracts", self.SCRIPT)

    def _mirror_repo(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dst_root = Path(tmp.name)
        for rel in self.AUTHORITATIVE_FILES:
            src = ROOT / rel
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        chat_dir = ROOT / "TKS_Bot_Windows/TKSDesktop/Core/Services/Chat"
        for src in sorted(chat_dir.glob("ChatService*.cs")):
            rel = src.relative_to(ROOT)
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        return dst_root

    def _replace_in_file(self, repo: Path, rel: str, old: str, new: str) -> None:
        path = repo / rel
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text, f"Expected pattern {old!r} not found in {rel}")
        path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")

    def test_real_repo_contracts_pass_and_ci_wired(self):
        json_run = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--root", str(ROOT), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(json_run.returncode, 0, json_run.stderr or json_run.stdout)
        payload = json.loads(json_run.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"], {"total": 9, "passed": 9, "failed": 0})
        self.assertEqual(tuple(c["id"] for c in payload["checks"]), self.EXPECTED_CHECK_IDS)
        self.assertTrue(all(c["ok"] and not c["errors"] for c in payload["checks"]))

        plain_run = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--root", str(ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(plain_run.returncode, 0, plain_run.stderr)
        self.assertIn("PASS (9/9 passed)", plain_run.stdout)

        workflow = (ROOT / ".github/workflows/backend.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/check_cross_platform_contracts.py", workflow)

    def test_windows_partial_chat_service_split_supported(self):
        repo = self._mirror_repo()
        chat_dir = repo / "TKS_Bot_Windows/TKSDesktop/Core/Services/Chat"
        for existing in chat_dir.glob("ChatService*.cs"):
            existing.unlink()
        (chat_dir / "ChatService.cs").write_text(
            'namespace TKSDesktop.Core.Services.Chat;\npublic sealed partial class ChatService {\n    private const string NoticeNotConnected = "chat.notConnected";\n}\n',
            encoding="utf-8",
            newline="\n",
        )
        (chat_dir / "ChatService.Sending.cs").write_text(
            "namespace TKSDesktop.Core.Services.Chat;\npublic sealed partial class ChatService {\n    public void Send() {\n        if (!_wss.IsConnected) { return NoticeNotConnected; }\n    }\n}\n",
            encoding="utf-8",
            newline="\n",
        )

        report = self.mod.check_contracts(repo)
        self.assertTrue(report["ok"], report)
        oq3 = next(c for c in report["checks"] if c["id"] == "reconnect_send_policy")
        self.assertEqual(
            oq3["platforms"]["windows"]["matchedFiles"],
            [
                "TKS_Bot_Windows/TKSDesktop/Core/Services/Chat/ChatService.Sending.cs",
                "TKS_Bot_Windows/TKSDesktop/Core/Services/Chat/ChatService.cs",
            ],
        )

    def test_fault_injection_fails_all_eight_contracts(self):
        mutations = [
            (
                "heartbeat_interval_ms",
                "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/ws/OkHttpBotWebSocketClient.kt",
                "delay(25_000L)",
                "delay(30_000L)",
            ),
            (
                "heartbeat_interval_ms",
                "Taki_Shiina_Bot/api/ws/connection_manager.py",
                'pong["pingTimestamp"] = ping_timestamp',
                "pass",
            ),
            (
                "streaming_timeout_ms",
                "TKS_Bot_Windows/TKSDesktop/Contracts/ProtocolConstants.cs",
                "StreamingTimeoutMs = 150_000;",
                "StreamingTimeoutMs = 120_000;",
            ),
            (
                "image_budget",
                "Taki_Shiina_Bot/services/chat/vision_limits.py",
                "MAX_INLINE_IMAGE_BYTES = 14_000_000",
                "MAX_INLINE_IMAGE_BYTES = 12_000_000",
            ),
            (
                "image_budget",
                "TKS_Bot_Linux/src/shared/levels.ts",
                "MAX_IMAGE_COUNT: 3,",
                "MAX_IMAGE_COUNT: 5,",
            ),
            (
                "image_budget",
                "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatImageAttachmentManager.kt",
                'if (mimeType != "image/jpeg" && mimeType != "image/png")',
                'if (mimeType != "image/jpeg" && mimeType != "image/webp")',
            ),
            (
                "cursor_reset_code",
                "Taki_Shiina_Bot/api/v1/history_media.py",
                "40910,",
                "40999,",
            ),
            (
                "cursor_reset_code",
                "TKS_Bot_Linux/mock-server/server.mjs",
                "undefined, 40910, 'reset'",
                "undefined, 40999, 'reset'",
            ),
            (
                "history_separator",
                "Taki_Shiina_Bot/services/application_service.py",
                'HISTORY_SEPARATOR = "──── 新的一天 ────"',
                'HISTORY_SEPARATOR = "--- new day ---"',
            ),
            (
                "notification_ids",
                "TKS_Bot_Linux/src/main/core/push/notification-service.ts",
                "NOTIFICATION_ID_LEVEL = 1006",
                "NOTIFICATION_ID_LEVEL = 1099",
            ),
            (
                "notification_ids",
                "TKS_Bot_Windows/TKSDesktop/Platform/Notification/SemanticNotificationId.cs",
                "Error = 1004,",
                "Error = 1044,",
            ),
            (
                "recovery_actions",
                "TKS_Bot_Linux/src/shared/errors.ts",
                "'retry_same_request'",
                "'retry_other_request'",
            ),
            (
                "recovery_actions",
                "Taki_Shiina_Bot/services/gamification/interaction_handler.py",
                'return "refresh_then_retry"',
                'return "reload_then_retry"',
            ),
            (
                "reconnect_send_policy",
                "TKS_Bot_Linux/src/main/core/chat/chat-service.ts",
                "throw new Error('NOT_CONNECTED')",
                "throw new Error('QUEUED_OFFLINE')",
            ),
            (
                "reconnect_send_policy",
                "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/OutboundMessageQueue.kt",
                "class OutboundMessageQueue",
                "class RemovedOutboundQueue",
            ),
        ]

        for idx, (check_id, rel, old, new) in enumerate(mutations):
            with self.subTest(check_id=check_id, rel=rel):
                repo = self._mirror_repo()
                self._replace_in_file(repo, rel, old, new)
                report = self.mod.check_contracts(repo)
                self.assertFalse(report["ok"])
                self.assertEqual(report["summary"]["failed"], 1)
                failed = [c for c in report["checks"] if not c["ok"]]
                self.assertEqual([c["id"] for c in failed], [check_id])
                self.assertTrue(failed[0]["errors"])
                if idx == 0:
                    proc = subprocess.run(
                        [sys.executable, str(self.SCRIPT), "--root", str(repo), "--json"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(proc.returncode, 1)
                    self.assertFalse(json.loads(proc.stdout)["ok"])

        # Fault-inject Windows OQ-3 across globbed ChatService*.cs files
        with self.subTest(check_id="reconnect_send_policy", rel="ChatService*.cs"):
            repo = self._mirror_repo()
            chat_dir = repo / "TKS_Bot_Windows/TKSDesktop/Core/Services/Chat"
            for path in chat_dir.glob("ChatService*.cs"):
                text = path.read_text(encoding="utf-8")
                if "!_wss.IsConnected" in text:
                    path.write_text(text.replace("!_wss.IsConnected", "false"), encoding="utf-8", newline="\n")
            report = self.mod.check_contracts(repo)
            self.assertFalse(report["ok"])
            self.assertEqual([c["id"] for c in report["checks"] if not c["ok"]], ["reconnect_send_policy"])

    def test_fault_injection_fails_http_long_timeouts_contract(self):
        mutations = [
            (
                "design/foundation-protocol-samples.json",
                '"interactionTimeoutMs": 130000',
                '"interactionTimeoutMs": 60000',
            ),
            (
                "design/foundation-protocol-samples.json",
                '"httpChatTimeoutMs": 130000',
                '"httpChatTimeoutMs": 30000',
            ),
            (
                "design/foundation-contracts.md",
                "130_000 ms",
                "30_000 ms",
            ),
            (
                "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/InteractionTimeoutInterceptor.kt",
                "chain.withReadTimeout(130, TimeUnit.SECONDS)",
                "chain.withReadTimeout(30, TimeUnit.SECONDS)",
            ),
            (
                "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/InteractionTimeoutInterceptor.kt",
                ' || path.endsWith("/chat")',
                "",
            ),
            (
                "TKS_Bot_Linux/src/shared/levels.ts",
                "INTERACTION_TIMEOUT_MS: 130_000,",
                "INTERACTION_TIMEOUT_MS: 60_000,",
            ),
            (
                "TKS_Bot_Linux/src/main/core/gamification/gamification-service.ts",
                "timeoutMs: PROTOCOL.INTERACTION_TIMEOUT_MS",
                "timeoutMs: PROTOCOL.REST_TIMEOUT_MS",
            ),
            (
                "TKS_Bot_Linux/src/main/core/chat/chat-service.ts",
                "timeoutMs: PROTOCOL.INTERACTION_TIMEOUT_MS",
                "timeoutMs: PROTOCOL.REST_TIMEOUT_MS",
            ),
            (
                "TKS_Bot_Windows/TKSDesktop/Contracts/ProtocolConstants.cs",
                "InteractionTimeoutMs = 130_000;",
                "InteractionTimeoutMs = 60_000;",
            ),
            (
                "TKS_Bot_Windows/TKSDesktop/Core/Services/GamificationService.cs",
                "ProtocolConstants.InteractionTimeoutMs",
                "ProtocolConstants.RestTimeoutMs",
            ),
            (
                "TKS_Bot_Windows/TKSDesktop/Core/Network/TransportPortAdapters.cs",
                "ProtocolConstants.InteractionTimeoutMs",
                "ProtocolConstants.RestTimeoutMs",
            ),
        ]

        for rel, old, new in mutations:
            with self.subTest(rel=rel, old=old):
                repo = self._mirror_repo()
                self._replace_in_file(repo, rel, old, new)
                report = self.mod.check_contracts(repo)
                self.assertFalse(report["ok"])
                self.assertEqual(report["summary"]["failed"], 1)
                failed = [c for c in report["checks"] if not c["ok"]]
                self.assertEqual([c["id"] for c in failed], ["http_long_timeouts_ms"])
                self.assertTrue(failed[0]["errors"])

    def test_missing_or_invalid_golden_source_returns_exit_code_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_run = subprocess.run(
                [sys.executable, str(self.SCRIPT), "--root", tmp, "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(missing_run.returncode, 1)
            missing_payload = json.loads(missing_run.stdout)
            self.assertFalse(missing_payload["ok"])
            self.assertEqual(missing_payload["checks"][0]["id"], "golden_source")

            bad_json = Path(tmp) / "design/foundation-protocol-samples.json"
            bad_json.parent.mkdir(parents=True, exist_ok=True)
            bad_json.write_text("{not valid json", encoding="utf-8")
            bad_run = subprocess.run(
                [sys.executable, str(self.SCRIPT), "--root", tmp, "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(bad_run.returncode, 1)
            self.assertFalse(json.loads(bad_run.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
