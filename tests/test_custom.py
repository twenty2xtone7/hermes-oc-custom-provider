"""Custom configuration, policy and real native-runtime routing without hosted calls."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hermes_oc_client import ModelRefused, OpenCodeClient, RuntimePool
from oc_catalog import CatalogError, SUPPORTED_PACKAGE, select_custom_model, select_model
from oc_custom import CustomConfigError, OpenCodeCustomClient, load_config
from oc_runtime import CatalogRefused, NativeRuntime
from tests.test_catalog import model


def provider_config(url="http://127.0.0.1:1234/v1"):
    return {"providers": {"local": {
        "name": "Local test provider", "package": SUPPORTED_PACKAGE,
        "settings": {"baseURL": url, "apiKey": "test-only"},
        "models": {"coder": {
            "modelID": "organization/upstream-coder", "name": "Custom coder",
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
            "limit": {"context": 32000, "output": 4096},
        }},
    }}}


class CustomConfigTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="oc-custom-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.scratch.cleanup)
        self.path = Path(self.scratch.name) / "opencode.jsonc"

    def write_config(self, config=None):
        self.path.write_text(json.dumps(config if config is not None else provider_config()))
        return load_config(self.path)

    def test_jsonc_preserves_strings_and_imports_only_providers(self):
        self.path.write_text('''{
            // This source must never be loaded as an entire OpenCode config.
            "plugins": ["do-not-import"], "instructions": ["do-not-import"],
            "providers": {"local": {
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": "https://example.test/v1//literal",},
                /* String delimiters inside strings are not comments. */
                "models": {"org/coder": {"name": "literal /* x */ , } \\\"",},},
            },},
        }''')
        loaded = load_config(self.path)
        self.assertEqual(loaded.model_ids, {"local/org/coder"})
        self.assertEqual(loaded.providers["local"]["settings"]["baseURL"], "https://example.test/v1//literal")
        client = OpenCodeCustomClient(custom_config=loaded)
        self.addCleanup(client.close)
        self.assertEqual(set(client._runtime_kwargs["providers"]), {"local"})

    def test_env_and_relative_file_references(self):
        key = Path(self.scratch.name) / "key.txt"
        key.write_text('file-secret "quoted"\n')
        config = provider_config()
        settings = config["providers"]["local"]["settings"]
        settings["apiKey"] = "{file:key.txt}"
        settings["baseURL"] = "{env:CUSTOM_TEST_ENDPOINT}/v1"
        with patch.dict(os.environ, CUSTOM_TEST_ENDPOINT="https://example.test"):
            loaded = self.write_config(config)
        self.assertEqual(loaded.providers["local"]["settings"]["apiKey"], 'file-secret "quoted"')
        self.assertEqual(loaded.providers["local"]["settings"]["baseURL"], "https://example.test/v1")
        self.assertNotIn("file-secret", repr(loaded))

    def test_ordered_credential_env_is_resolved_without_forwarding(self):
        config = provider_config()
        provider = config["providers"]["local"]
        del provider["settings"]["apiKey"]
        provider["env"] = ["CUSTOM_TEST_MISSING", "CUSTOM_TEST_KEY"]
        with patch.dict(os.environ, {"CUSTOM_TEST_KEY": "private-test-key"}, clear=True):
            loaded = self.write_config(config)
        self.assertEqual(loaded.providers["local"]["settings"]["apiKey"], "private-test-key")
        self.assertEqual(loaded.providers["local"]["env"], [])

    def test_missing_credential_has_actionable_error_without_secret(self):
        config = provider_config()
        config["providers"]["local"]["settings"]["apiKey"] = "{env:CUSTOM_TEST_MISSING}"
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(CustomConfigError, "not set"):
            self.write_config(config)

    def test_invalid_config_is_refused(self):
        for value in ([], {}, {"providers": []}, {"providers": {"local": {}}},
                      {"providers": {"bad/id": {"models": {"x": {}}}}},
                      {"providers": {"local": {"models": {"x": None}}}}):
            with self.subTest(value=value), self.assertRaises(CustomConfigError):
                self.write_config(value)
        self.path.write_text('{"providers": {')
        with self.assertRaisesRegex(CustomConfigError, "JSON/JSONC"):
            load_config(self.path)
        with self.assertRaisesRegex(CustomConfigError, "absolute"):
            load_config("relative.json")

    def test_disabled_models_are_not_in_allowlist(self):
        config = provider_config()
        config["providers"]["local"]["models"]["off"] = {"disabled": True}
        self.assertEqual(self.write_config(config).model_ids, {"local/coder"})

    def test_catalog_only_providers_are_not_imported_or_resolved(self):
        config = provider_config()
        config["providers"]["unrelated-account"] = {
            "settings": {"apiKey": "{env:CUSTOM_TEST_UNRELATED_KEY}"},
        }
        with patch.dict(os.environ, {}, clear=True):
            loaded = self.write_config(config)
        self.assertEqual(set(loaded.providers), {"local"})
        self.assertEqual(loaded.model_ids, {"local/coder"})

    def test_config_and_credentials_change_runtime_identity(self):
        config = provider_config()
        first = self.write_config(config)
        self.assertEqual(first.fingerprint, load_config(self.path).fingerprint)
        config["providers"]["local"]["settings"]["apiKey"] = "different-test-key"
        second = self.write_config(config)
        one = OpenCodeCustomClient(custom_config=first)
        two = OpenCodeCustomClient(custom_config=second)
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        self.assertNotEqual(one.runtime_identity, two.runtime_identity)
        scope = {"profile_home": str(self.path.parent), "lane": "same-conversation"}
        free = OpenCodeClient()
        self.addCleanup(free.close)
        with (patch.object(RuntimePool, "acquire") as acquire, patch("oc_affinity.prune_once"),
              patch("oc_affinity.native_root", return_value=self.path.parent / "runtime")):
            free._acquire_owner(scope, "local/coder")
            free_key = acquire.call_args.args[0]
            one._acquire_owner(scope, "local/coder")
            custom_key = acquire.call_args.args[0]
            two._acquire_owner(scope, "local/coder")
            changed_key = acquire.call_args.args[0]
        self.assertEqual(len({free_key, custom_key, changed_key}), 3)

    def test_custom_catalog_waits_for_initial_models_and_revalidates(self):
        loaded = self.write_config()
        row = model("coder", providerID="local")
        for action in ("discovery", "inference"):
            with self.subTest(action=action):
                runtime = Mock(alive=True)
                runtime.catalog.side_effect = [[], [model()], [row], []]
                client = OpenCodeCustomClient(custom_config=loaded, runtime=runtime)
                self.addCleanup(client.close)
                if action == "discovery":
                    self.assertEqual(client.list_models(timeout=1), ["local/coder"])
                else:
                    self.assertEqual(client._select_record(runtime, "local/coder")["id"], "coder")
                with self.assertRaises(ModelRefused):
                    client.select_model("local/coder")

    def test_incomplete_initial_catalog_times_out_instead_of_returning_empty(self):
        runtime = Mock(alive=True)
        runtime.catalog.return_value = []
        client = OpenCodeCustomClient(custom_config=self.write_config(), runtime=runtime)
        self.addCleanup(client.close)
        with self.assertRaisesRegex(CatalogRefused, "custom.*catalog"):
            client.list_models(timeout=0)

    def test_paid_custom_model_and_live_revalidation(self):
        client = OpenCodeCustomClient(custom_config=self.write_config())
        self.addCleanup(client.close)
        paid = model("coder", providerID="local", cost=[{"input": 2, "output": 3}])
        self.assertEqual(client.select_model("local/coder", records=[paid])["providerID"], "local")
        with self.assertRaises(CatalogError):
            select_model([paid], "local/coder")
        for identity in ("coder", "other/coder", "local/missing", "local/coder "):
            with self.subTest(identity=identity), self.assertRaises(ModelRefused):
                client.select_model(identity, records=[paid])
        for row in (dict(paid, enabled=False), dict(paid, package="unsupported")):
            with self.assertRaises(ModelRefused):
                client._select_record(type("Runtime", (), {"catalog": lambda _, timeout=None: [row]})(), "local/coder")

    def test_same_model_id_in_two_providers_is_unambiguous(self):
        rows = [model("coder", providerID="one"), model("coder", providerID="two")]
        self.assertEqual(select_custom_model(rows, "two/coder", {"one/coder", "two/coder"})["providerID"], "two")


class CustomRuntimeTests(unittest.TestCase):
    def test_real_binary_routes_custom_model_without_test_companion(self):
        from tests.runtime.helpers import READ_FILE_TOOL, installed_binary
        from tests.runtime.fixture import Fixture

        binary = installed_binary()
        if binary is None:
            self.skipTest("installed official OpenCode binary required")
        fixture = Fixture(["text_stop"]).start()
        self.addCleanup(fixture.stop)
        with tempfile.TemporaryDirectory(prefix="oc-custom-runtime-", dir=os.environ.get("TMPDIR")) as scratch:
            path = Path(scratch) / "custom.json"
            config = provider_config(fixture.base_url)
            config["plugins"] = ["do-not-import"]
            path.write_text(json.dumps(config))
            client = OpenCodeCustomClient(custom_config_path=path, binary=str(binary), root=scratch)
            try:
                self.assertEqual(client.list_models(timeout=60), ["local/coder"])
                native = client.runtime
                self.assertIs(type(native), NativeRuntime)
                private_config = json.loads((native.workspace / "opencode.json").read_text())
                self.assertEqual(private_config["plugins"], [{"package": str(Path(__file__).resolve().parents[1] / "companion")}])
                completion = client.complete(
                    model="local/coder", messages=[{"role": "user", "content": "hello custom model"}],
                    tools=[READ_FILE_TOOL],
                )
                self.assertEqual(completion.choices[0].message.content, "fixture text")
                self.assertEqual(fixture.request_count, 1)
                self.assertEqual(fixture.records[0]["body"]["model"], "organization/upstream-coder")
                self.assertEqual(fixture.records[0]["authorization"], "Bearer test-only")
                self.assertNotIn("apiKey", json.dumps(client.list_model_details()))
                self.assertNotIn("test-only", json.dumps(client.list_model_details()))
                self.assertEqual((native.workspace / "opencode.json").stat().st_mode & 0o777, 0o600)
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
