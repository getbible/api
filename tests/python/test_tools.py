"""The helper programs under src/bin: render, tokens."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "src" / "bin"


def run(tool: str, *args: str, check: bool = True, **kwargs):
    return subprocess.run([sys.executable, str(BIN / tool), *args], capture_output=True, text=True, check=check, **kwargs)


class RenderTest(unittest.TestCase):
    def render(self, text: str, **variables: str) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".tmpl", delete=False) as handle:
            handle.write(text)
        try:
            return run("getbible-render", handle.name, *[f"{k}={v}" for k, v in variables.items()]).stdout
        finally:
            os.unlink(handle.name)

    def test_variables_and_nested_blocks(self) -> None:
        text = "a{{#IF X}}[{{#IF Y}}y{{/IF}}{{Z}}]{{/IF}}{{#UNLESS X}}no{{/UNLESS}}b"
        self.assertEqual(self.render(text, X="true", Y="true", Z="z"), "a[yz]b")
        self.assertEqual(self.render(text, X="true", Y="false"), "a[]b")
        self.assertEqual(self.render(text, X="0"), "anob")
        self.assertEqual(self.render("{{MISSING}}-"), "-")

    def test_unterminated_block_fails(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            self.render("{{#IF X}}oops")


class TokensTest(unittest.TestCase):
    def test_lifecycle_and_map(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = os.path.join(directory, "tokens.json")
            created = json.loads(run("getbible-tokens", store, "add", "--label", "app one").stdout)
            self.assertTrue(created["token"].startswith("gb"))
            self.assertEqual(len(created["token"]), 54)
            self.assertEqual(created["token"], created["token"].lower())
            self.assertEqual(oct(os.stat(store).st_mode & 0o777), "0o600")
            listing = run("getbible-tokens", store, "list").stdout
            self.assertIn("app one", listing)
            rendered = run("getbible-tokens", store, "render-map", "api.example.test").stdout
            self.assertEqual(rendered.strip(), f'"api.example.test Bearer {created["token"]}" "{created["id"]}";')
            run("getbible-tokens", store, "revoke", created["id"])
            self.assertEqual(run("getbible-tokens", store, "render-map", "api.example.test").stdout, "")
            self.assertEqual(run("getbible-tokens", store, "count").stdout.strip(), "0")
            expired = json.loads(run("getbible-tokens", store, "add", "--label", "old", "--expires", "2000-01-01").stdout)
            self.assertEqual(run("getbible-tokens", store, "count").stdout.strip(), "0")
            self.assertIn(expired["id"], run("getbible-tokens", store, "list").stdout)
