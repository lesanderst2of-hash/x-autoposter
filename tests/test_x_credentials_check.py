"""Synthetic credentials only; prove diagnostics disclose no values or access state."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_x_reader_credentials.py"
spec = importlib.util.spec_from_file_location("check_x_reader_credentials", SCRIPT)
CHECK = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CHECK)


class CredentialCheckTests(unittest.TestCase):
    def test_missing_and_invalid_fields_are_reported_separately_without_normalization(self):
        valid = "synthetic_auth_fixture"
        cases = (None, "", "short", " " + valid, valid + " ", valid + "\n",
                 '"' + valid + '"', "ct0=" + valid, "a" * 513, "中文凭据值仅为测试")
        for invalid in cases:
            with self.subTest(invalid=invalid):
                supplied = {"TWITTER_AUTH_TOKEN": valid}
                if invalid is not None:
                    supplied["TWITTER_CT0"] = invalid
                shown = CHECK.credential_flags(supplied)
                self.assertEqual(shown["TWITTER_AUTH_TOKEN"], {"present": True, "valid_format": True})
                self.assertEqual(shown["TWITTER_CT0"],
                                 {"present": bool(invalid), "valid_format": False})

    def test_valid_boundaries_and_allowed_characters(self):
        for value in ("a" * 8, "b" * 512, "Synthetic_value-123"):
            with self.subTest(value=value):
                supplied = {name: value for name in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")}
                shown = CHECK.credential_flags(supplied)
                self.assertTrue(all(field == {"present": True, "valid_format": True}
                                    for field in shown.values()))

    def test_only_named_fields_are_consumed_and_stdout_contains_only_booleans(self):
        class ExplicitFields(dict):
            def get(self, name, default=None):
                if name not in {"TWITTER_AUTH_TOKEN", "TWITTER_CT0"}:
                    raise AssertionError("unexpected environment access")
                return super().get(name, default)

        supplied = ExplicitFields(TWITTER_AUTH_TOKEN="private_synthetic_fixture",
                                  TWITTER_CT0="synthetic-invalid-value\n",
                                  DATABASE_URL="private_db_fixture", OPENAI_API_KEY="private_ai_fixture")
        output = io.StringIO()
        with redirect_stdout(output), patch("builtins.open", side_effect=AssertionError("file access")):
            code = CHECK.main(supplied)
        self.assertEqual(code, 2)
        shown = json.loads(output.getvalue())
        self.assertEqual(set(shown), {"TWITTER_AUTH_TOKEN", "TWITTER_CT0"})
        for field in shown.values():
            self.assertEqual(set(field), {"present", "valid_format"})
            self.assertTrue(all(type(value) is bool for value in field.values()))
        for private in supplied.values():
            self.assertNotIn(private, output.getvalue())

    def test_standalone_uses_synthetic_env_and_no_project_imports_or_local_files(self):
        supplied = {"TWITTER_AUTH_TOKEN": "synthetic_auth_fixture", "TWITTER_CT0": "synthetic_ct0_fixture"}
        if os.name == "nt":
            supplied["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run([sys.executable, "-I", str(SCRIPT)], env=supplied,
                                       cwd=directory, capture_output=True, text=True, check=False)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr, "")
        self.assertEqual(json.loads(completed.stdout), {
            "TWITTER_AUTH_TOKEN": {"present": True, "valid_format": True},
            "TWITTER_CT0": {"present": True, "valid_format": True},
        })

    def test_workflow_keeps_diagnostic_modes_separate_from_collection(self):
        # No YAML package is needed for these fixed security-relevant step sections.
        source = (ROOT / ".github" / "workflows" / "agent-reach-x.yml").read_text()
        doctor = source.split("      - name: Keyless environment diagnosis\n", 1)[1].split("      - name:", 1)[0]
        diagnostic = source.split("      - name: Offline credential presence and format only\n", 1)[1].split("      - name:", 1)[0]
        sample = source.split("      - name: Bounded X collection only\n", 1)[1].split("      - name:", 1)[0]
        self.assertNotIn("env:", doctor)
        self.assertIn("inputs.mode == 'credentials-check'", diagnostic)
        self.assertIn("run: python scripts/check_x_reader_credentials.py", diagnostic)
        self.assertEqual([line.strip().split(":", 1)[0] for line in diagnostic.splitlines()
                          if line.startswith("          ")], ["TWITTER_AUTH_TOKEN", "TWITTER_CT0"])
        self.assertNotIn("DATABASE_URL", diagnostic)
        self.assertNotIn("track-x", diagnostic)
        self.assertIn("secrets.TWITTER_CT0 || secrets.CT0", diagnostic)
        self.assertIn("if: github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.mode == 'sample')", sample)
        self.assertNotIn("  schedule:", source)
        self.assertIn("  workflow_dispatch:", source)


if __name__ == "__main__":
    unittest.main()
