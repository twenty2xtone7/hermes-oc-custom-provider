"""Custom-router EOF compatibility against the real native runtime."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from oc_custom import OpenCodeCustomClient, load_config
from oc_runtime import CompletionRefused
from tests.runtime.fixture import Fixture
from tests.runtime.helpers import READ_FILE_TOOL, installed_binary
from tests.test_custom import provider_config


class EofFixture(Fixture):
    def sse(self, body, mode):
        base_mode = {"text_no_finish": "text_stop", "tool_call_invalid_json": "native_read"}.get(mode, mode)
        for chunk in super().sse(body, base_mode):
            if chunk == b"data: [DONE]\n\n":
                continue
            if mode in {"text_no_finish", "tool_call_invalid_json"}:
                event = json.loads(chunk[5:])
                for choice in event.get("choices", []):
                    if mode == "text_no_finish":
                        choice["finish_reason"] = None
                    for call in choice.get("delta", {}).get("tool_calls", []):
                        arguments = call.get("function", {}).get("arguments")
                        if arguments:
                            call["function"]["arguments"] = arguments[:-1]
                chunk = f"data: {json.dumps(event)}\n\n".encode()
            yield chunk


class CustomEofTests(unittest.TestCase):
    def make_client(self, mode, *, allow_eof):
        binary = installed_binary()
        if binary is None:
            self.skipTest("installed official OpenCode binary required")
        scratch = tempfile.TemporaryDirectory(prefix="oc-eof-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(scratch.cleanup)
        fixture = EofFixture([mode], marker=str(Path(scratch.name) / "not-executed")).start()
        self.addCleanup(fixture.stop)
        path = Path(scratch.name) / "custom.json"
        path.write_text(json.dumps(provider_config(fixture.base_url)))
        config = replace(load_config(path), allow_eof_completion=allow_eof)
        client = OpenCodeCustomClient(custom_config=config, binary=binary, root=scratch.name, timeout=20)
        self.addCleanup(client.close)
        return client, fixture

    def complete(self, client):
        return client.complete(model="local/coder", messages=[{"role": "user", "content": "hello"}],
                               tools=[READ_FILE_TOOL])

    def test_complete_text_at_eof_requires_opt_in(self):
        strict, _ = self.make_client("text_stop", allow_eof=False)
        with self.assertRaisesRegex(CompletionRefused, r"without \[DONE\]"):
            self.complete(strict)
        compatible, fixture = self.make_client("text_stop", allow_eof=True)
        response = self.complete(compatible)
        self.assertEqual(response.choices[0].message.content, "fixture text")
        self.assertEqual(fixture.request_count, 1)

    def test_eof_compatibility_keeps_terminal_and_tool_validation(self):
        for mode in ("text_no_finish", "text_no_usage", "text_bad_usage", "text_conflicting_finish", "text_length",
                     "tool_call_invalid", "tool_call_invalid_json", "tool_call_error"):
            with self.subTest(mode=mode):
                client, fixture = self.make_client(mode, allow_eof=True)
                fixture.chunk_sizes = [65536]
                with self.assertRaises(CompletionRefused):
                    self.complete(client)
                self.assertEqual(fixture.request_count, 1)
                self.assertFalse(Path(fixture.marker).exists())

    def test_complete_tool_call_at_eof_is_forwarded_without_execution(self):
        client, fixture = self.make_client("native_read", allow_eof=True)
        response = self.complete(client)
        calls = response.choices[0].message.tool_calls
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].function.name, "read_file")
        self.assertEqual(json.loads(calls[0].function.arguments)["path"], fixture.marker)
        self.assertFalse(Path(fixture.marker).exists())


class CustomEofConfigurationTests(unittest.TestCase):
    def test_profile_setting_changes_identity_and_only_custom_runtime_options(self):
        from hermes_cli.plugins_state import save_plugin_setting
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from hermes_oc_client import OpenCodeClient

        with tempfile.TemporaryDirectory(prefix="oc-eof-config-", dir=os.environ.get("TMPDIR")) as scratch:
            token = set_hermes_home_override(scratch)
            self.addCleanup(reset_hermes_home_override, token)
            path = Path(scratch) / "custom.json"
            path.write_text(json.dumps(provider_config()))
            save_plugin_setting("oc-free-provider", ("custom_config_path",), str(path))
            strict = load_config()
            save_plugin_setting("oc-free-provider", ("custom_allow_eof_completion",), True)
            compatible = load_config()
            self.assertNotEqual(strict.fingerprint, compatible.fingerprint)
            custom = OpenCodeCustomClient(custom_config=compatible)
            free = OpenCodeClient()
            self.addCleanup(custom.close)
            self.addCleanup(free.close)
            self.assertIs(custom._runtime_kwargs["allow_eof_completion"], True)
            self.assertNotIn("allow_eof_completion", free._runtime_kwargs)


if __name__ == "__main__":
    unittest.main()
