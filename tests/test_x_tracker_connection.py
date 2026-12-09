"""Fixture tokens and local files only: no X account, API traffic or publish changes."""

import contextlib
import getpass
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from xautoposter.ai_connection import CredentialsError
from xautoposter.security import local_file_lock
from xautoposter.x_tracker_connection import (
    TOKEN_ENV, prompt_token, save_from_prompt, store_token, validate_token,
)

TOKEN = "fixture_x_read_token_" + "abc123" * 5
ROOT = Path(__file__).resolve().parents[1]


class TrackerCredentialsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / ".env"

    def tearDown(self):
        self.temp.cleanup()

    def test_validates_ordinary_and_url_encoded_tokens_without_returning_secret(self):
        for token in (TOKEN, TOKEN + "+/==", TOKEN + "%2B%2F%3D", "a" * 20, "a" * 4096):
            with self.subTest(length=len(token)):
                self.assertIsNone(validate_token(token))

    def test_rejects_whitespace_injection_encoding_and_invalid_lengths_without_echo(self):
        bad = (
            None, "", "a" * 19, "a" * 4097, "Bearer " + TOKEN,
            TOKEN + "\nAUTOPOST_ENABLED=true", " " + TOKEN, TOKEN + "\t",
            TOKEN + "\r", TOKEN + "%0A", TOKEN + "%20", TOKEN + "%22",
            TOKEN + "%ZZ", TOKEN + "%", TOKEN + ";true", TOKEN + "$(echo secret)",
        )
        for token in bad:
            with self.subTest(value_type=type(token).__name__):
                with self.assertRaises(CredentialsError) as caught:
                    store_token(self.path, token)
                self.assertNotIn(TOKEN, str(caught.exception))
                self.assertFalse(self.path.exists())
                self.assertFalse(Path(str(self.path) + ".credentials.lock").exists())

    def test_only_replaces_read_token_and_preserves_existing_credentials_and_switches(self):
        original = (
            "# existing operator preferences\nAUTOPOST_ENABLED=true\nX_TRACKER_ENABLED=false\n"
            "OPENAI_API_KEY=fixture_openai_untouched\nBUFFER_API_KEY=fixture_buffer_untouched\n"
            "DATABASE_URL=fixture_database_untouched\nOTHER_SETTING=\"retain exactly\"\n"
            "SOURCE_X_BEARER_TOKEN=old\n SOURCE_X_BEARER_TOKEN =duplicate\n"
        )
        self.path.write_text(original, encoding="utf-8")
        result = store_token(self.path, TOKEN)
        self.assertEqual(self.path.read_text(), original.split("SOURCE_X_BEARER_TOKEN=old")[0] + TOKEN_ENV + "=" + TOKEN + "\n")
        self.assertEqual(result["status"], "local_saved_unverified")
        self.assertFalse(result["authentication_verified"])
        self.assertFalse(result["api_access_verified"])
        self.assertFalse(result["sampling_enabled_by_this_action"])
        self.assertFalse(result["tracker_controls_changed"])
        self.assertFalse(result["publish_controls_changed"])
        self.assertFalse(result["cloud_credentials_changed"])
        self.assertEqual(result["network_requests_attempted"], 0)
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertNotIn(TOKEN, repr(result))
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_creates_parent_and_private_file_without_enabling_sampling(self):
        path = self.path.parent / "new" / ".env"
        store_token(path, TOKEN)
        self.assertEqual(path.read_text(), TOKEN_ENV + "=" + TOKEN + "\n")
        self.assertNotIn("AUTOPOST_ENABLED", path.read_text())
        self.assertNotIn("X_TRACKER_ENABLED", path.read_text())

    def test_malformed_existing_env_is_preserved(self):
        original = "AUTOPOST_ENABLED=true\nnot a valid assignment\n"
        self.path.write_text(original)
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)
        self.assertEqual(self.path.read_text(), original)

    def test_oversized_existing_env_is_preserved(self):
        original = "#" + "a" * 32000
        self.path.write_text(original)
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)
        self.assertEqual(self.path.read_text(), original)

    def test_directory_target_is_rejected(self):
        self.path.mkdir()
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)

    @unittest.skipIf(os.name == "nt", "Windows symlink privileges vary")
    def test_symlink_credentials_and_parent_and_lock_are_rejected(self):
        target = self.path.parent / "original"
        target.write_text("AUTOPOST_ENABLED=true\n")
        self.path.symlink_to(target)
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)
        self.path.unlink()
        link_dir = self.path.parent / "linked"
        link_dir.symlink_to(self.path.parent, target_is_directory=True)
        with self.assertRaises(CredentialsError):
            store_token(link_dir / ".env", TOKEN)
        Path(str(self.path) + ".credentials.lock").symlink_to(target)
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)
        self.assertEqual(target.read_text(), "AUTOPOST_ENABLED=true\n")
        self.assertFalse(self.path.exists())

    @unittest.skipIf(os.name == "nt", "Windows symlink privileges vary")
    def test_broken_symlink_credentials_are_rejected(self):
        self.path.symlink_to(self.path.parent / "absent")
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)

    @unittest.skipIf(os.name == "nt", "POSIX hard-link fixture")
    def test_hardlinked_credentials_and_lock_are_rejected(self):
        target = self.path.parent / "original"
        target.write_text("AUTOPOST_ENABLED=true\n")
        os.link(target, self.path)
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)
        self.path.unlink()
        os.link(target, str(self.path) + ".credentials.lock")
        with self.assertRaises(CredentialsError):
            store_token(self.path, TOKEN)
        self.assertEqual(target.read_text(), "AUTOPOST_ENABLED=true\n")

    def test_existing_credential_lock_prevents_write(self):
        self.path.write_text("AUTOPOST_ENABLED=true\n")
        with local_file_lock(str(self.path) + ".credentials.lock") as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(CredentialsError):
                store_token(self.path, TOKEN)
        self.assertEqual(self.path.read_text(), "AUTOPOST_ENABLED=true\n")

    def test_failed_atomic_write_preserves_existing_file_and_has_no_secret_diagnostic(self):
        original = "AUTOPOST_ENABLED=true\n"
        self.path.write_text(original)
        with patch("xautoposter.x_tracker_connection.atomic_write", side_effect=OSError(TOKEN)):
            result = save_from_prompt(self.path, prompt=lambda: TOKEN)
        self.assertEqual(result["status"], "not_saved")
        self.assertNotIn(TOKEN, repr(result))
        self.assertEqual(self.path.read_text(), original)

    def test_save_never_uses_network_or_changes_environment(self):
        settings = {"AUTOPOST_ENABLED": "true", "X_TRACKER_ENABLED": "false", TOKEN_ENV: "old_fixture"}
        with patch.dict(os.environ, settings, clear=True), \
                patch("socket.socket", side_effect=AssertionError("no network")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
            result = save_from_prompt(self.path, prompt=lambda: TOKEN)
            self.assertEqual(dict(os.environ), settings)
        self.assertTrue(result["token_saved"])
        self.assertTrue(result["environment_override_present"])
        self.assertNotIn("old_fixture", repr(result))

    def test_prompt_requires_interactive_hidden_terminal(self):
        with patch("sys.stdin.isatty", return_value=False), patch("getpass.getpass") as get:
            with self.assertRaises(CredentialsError):
                prompt_token()
            get.assert_not_called()

    def test_prompt_rejects_echo_fallback_and_does_not_trim_whitespace(self):
        def echo_warning(*args):
            warnings.warn("cannot hide input", getpass.GetPassWarning)

        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", side_effect=echo_warning):
            with self.assertRaises(CredentialsError):
                prompt_token()
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=" " + TOKEN):
            with self.assertRaises(CredentialsError):
                prompt_token()

    def test_cancellation_and_input_error_leave_file_untouched(self):
        self.path.write_text("AUTOPOST_ENABLED=true\n")
        for error in (KeyboardInterrupt(), EOFError()):
            if isinstance(error, EOFError):
                with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", side_effect=error):
                    result = save_from_prompt(self.path)
            else:
                result = save_from_prompt(self.path, prompt=lambda: (_ for _ in ()).throw(error))
            self.assertFalse(result["token_saved"])
            self.assertEqual(self.path.read_text(), "AUTOPOST_ENABLED=true\n")

    @unittest.skipUnless(os.name == "posix", "PTY terminal test requires POSIX")
    def test_real_terminal_hidden_input_does_not_echo_token(self):
        import pty
        import select
        import time

        master, slave = pty.openpty()
        code = (
            "import sys;from xautoposter.x_tracker_connection import save_from_prompt;"
            "result=save_from_prompt(sys.argv[1]);print(result['status'],flush=True)"
        )
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", code, str(self.path)],
            stdin=slave, stdout=slave, stderr=slave, cwd=ROOT,
        )
        os.close(slave)
        output, sent = b"", False
        deadline = time.monotonic() + 5
        try:
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        part = os.read(master, 4096)
                    except OSError:
                        break
                    if not part:
                        break
                    output += part
                    if not sent and b"Bearer Token" in output:
                        os.write(master, (TOKEN + "\n").encode())
                        sent = True
                if b"local_saved_unverified" in output:
                    break
            child.wait(timeout=2)
            self.assertTrue(sent)
            self.assertEqual(child.returncode, 0, output.decode(errors="replace"))
            self.assertNotIn(TOKEN.encode(), output)
            self.assertIn(b"local_saved_unverified", output)
            self.assertIn(TOKEN, self.path.read_text())
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=2)
            os.close(master)


class TrackerScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("connect_x_tracker_fixture", ROOT / "scripts/connect_x_tracker.py")
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)

    def test_script_rejects_secret_argv_without_printing_it(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(self.script, "save_from_prompt") as save:
            result = self.script.main(["--token", TOKEN])
        self.assertEqual(result, 2)
        self.assertNotIn(TOKEN, output.getvalue())
        save.assert_not_called()

    def test_success_text_is_local_unverified_and_names_required_cloud_gates(self):
        output = io.StringIO()
        result = {
            "status": "local_saved_unverified", "token_saved": True,
            "message": "已仅保存本机X读取凭据；尚未验证认证、访问资格或余额，追踪开关未改变。",
        }
        with contextlib.redirect_stdout(output), patch.object(self.script, "save_from_prompt", return_value=result) as save:
            self.assertEqual(self.script.main([]), 0)
        save.assert_called_once_with(ROOT / ".env")
        for text in ("尚未验证", "SOURCE_X_BEARER_TOKEN", "X_TRACKER_ENABLED=true", "x_tracking.enabled=true", "单独计费"):
            self.assertIn(text, output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())

    def test_command_has_no_install_or_token_argument(self):
        command = (ROOT / "connect-x-tracker.command").read_text()
        self.assertIn(".venv/bin/python", command)
        self.assertIn("-u PYTHONPATH -u PYTHONHOME", command)
        self.assertIn("scripts/connect_x_tracker.py", command)
        for forbidden in ("pip install", "curl ", "wget ", "--token", "SOURCE_X_BEARER_TOKEN="):
            self.assertNotIn(forbidden, command)


if __name__ == "__main__":
    unittest.main()
