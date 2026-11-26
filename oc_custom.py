"""Explicit OpenCode provider imports for the separate custom-model profile."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

if __package__:
    from . import oc_catalog
    from .hermes_oc_client import ModelRefused, OpenCodeClient
    from .oc_runtime import CatalogRefused
else:
    import oc_catalog
    from hermes_oc_client import ModelRefused, OpenCodeClient
    from oc_runtime import CatalogRefused


class CustomConfigError(ValueError):
    """The explicitly selected custom provider configuration is unusable."""


_JSONC_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,\s*(?=[}\]])')
_VARIABLE = re.compile(r"\{(env|file):([^{}]+)\}")


def _configured_settings() -> dict:
    from hermes_cli.config import load_config_readonly
    from hermes_cli.plugins_state import _nested_plugin_value

    value = _nested_plugin_value(
        load_config_readonly() or {},
        ("plugins", "entries", "oc-free-provider", "settings"), {},
    )
    return value if isinstance(value, dict) else {}


def configured_path() -> str | None:
    value = _configured_settings().get("custom_config_path")
    return value if isinstance(value, str) and value.strip() else None


def _resolve_values(value, directory: Path):
    if isinstance(value, dict):
        return {key: _resolve_values(item, directory) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_values(item, directory) for item in value]
    if not isinstance(value, str):
        return value

    def substitute(match):
        kind, name = match.groups()
        if kind == "env":
            if name not in os.environ:
                raise CustomConfigError(f"custom provider environment variable {name!r} is not set")
            return os.environ[name]
        path = Path(name).expanduser()
        if not path.is_absolute():
            path = directory / path
        try:
            return path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise CustomConfigError("cannot read a custom provider {file:...} reference") from None

    return _VARIABLE.sub(substitute, value)


@dataclass(frozen=True)
class CustomConfig:
    path: Path
    providers: dict = field(repr=False)
    model_ids: frozenset[str]
    fingerprint: str
    allow_eof_completion: bool = False


def load_config(path: str | Path | None = None) -> CustomConfig:
    settings = _configured_settings() if path is None else {}
    raw = path if path is not None else settings.get("custom_config_path")
    allow_eof_completion = settings.get("custom_allow_eof_completion", False)
    if type(allow_eof_completion) is not bool:
        raise CustomConfigError("custom_allow_eof_completion must be true or false")
    if not raw:
        raise CustomConfigError(
            "opencode-custom requires plugins.entries.oc-free-provider.settings.custom_config_path "
            "pointing to an OpenCode JSON or JSONC file with a providers map"
        )
    source = Path(raw).expanduser()
    if not source.is_absolute():
        raise CustomConfigError("custom_config_path must be an absolute path")
    source = source.resolve()
    try:
        text = source.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise CustomConfigError(f"cannot read custom_config_path: {source}") from None
    text = _JSONC_TOKEN.sub(lambda m: m[0] if m[0].startswith('"') else " ", text)
    text = _TRAILING_COMMA.sub(lambda m: m[1] or "", text)
    try:
        document = json.loads(text)
    except ValueError:
        raise CustomConfigError("custom_config_path is not valid JSON/JSONC") from None
    providers = document.get("providers") if isinstance(document, dict) else None
    if not isinstance(providers, dict) or not providers:
        raise CustomConfigError("custom_config_path must contain a non-empty OpenCode V2 providers map")
    declared = {}
    for provider_id, provider in providers.items():
        if not isinstance(provider, dict):
            raise CustomConfigError(f"custom provider {provider_id!r} must be an object")
        if "models" in provider and provider["models"] != {}:
            declared[provider_id] = provider
    if not declared:
        raise CustomConfigError("custom_config_path requires at least one explicit non-empty models map")
    providers = _resolve_values(declared, source.parent)
    models = set()
    for provider_id, provider in providers.items():
        if not provider_id or provider_id != provider_id.strip() or "/" in provider_id:
            raise CustomConfigError("custom provider IDs must be non-empty and contain no slash or edge spaces")
        definitions = provider.get("models")
        if not isinstance(definitions, dict) or not definitions:
            raise CustomConfigError(f"custom provider {provider_id!r} requires an explicit non-empty models map")
        settings = provider.setdefault("settings", {})
        if not isinstance(settings, dict):
            raise CustomConfigError(f"custom provider {provider_id!r} settings must be an object")
        names = provider.get("env", [])
        if not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names):
            raise CustomConfigError(f"custom provider {provider_id!r} env must be a list of variable names")
        # Resolve credential lookup without forwarding variables that could alter
        # the child process's config, plugin loading, HOME or executable search.
        if "apiKey" not in settings:
            credential = next((os.environ[name] for name in names if os.environ.get(name)), None)
            if credential is not None:
                settings["apiKey"] = credential
            elif names:
                raise CustomConfigError(f"no credential is set for custom provider {provider_id!r}")
        provider["env"] = []
        for model_id, definition in definitions.items():
            if not model_id or model_id != model_id.strip():
                raise CustomConfigError(f"custom provider {provider_id!r} has an invalid model ID")
            if not isinstance(definition, dict):
                raise CustomConfigError(f"custom model {provider_id}/{model_id} must be an object")
            if definition.get("disabled") is not True and provider.get("disabled") is not True:
                models.add(f"{provider_id}/{model_id}")
    # Fingerprint resolved values as well as the path: changed endpoints or
    # credentials must never reuse a retained runtime's old configuration.
    encoded = json.dumps([str(source), providers, allow_eof_completion], sort_keys=True, ensure_ascii=False).encode()
    return CustomConfig(source, providers, frozenset(models), hashlib.sha256(encoded).hexdigest(), allow_eof_completion)


class OpenCodeCustomClient(OpenCodeClient):
    def __init__(self, *, custom_config_path: str | Path | None = None,
                 custom_config: CustomConfig | None = None, **kwargs):
        self.custom_config = custom_config if custom_config is not None else load_config(custom_config_path)
        self.runtime_identity = f"opencode-custom:{self.custom_config.fingerprint}"
        super().__init__(**kwargs)
        self._runtime_kwargs["providers"] = self.custom_config.providers
        self._runtime_kwargs["allow_eof_completion"] = self.custom_config.allow_eof_completion
        self._catalog_ready_runtime = None

    def _runtime_catalog(self, runtime, *, timeout: float | None = None) -> list[dict]:
        budget = self.timeout if timeout is None else max(0.0, timeout)
        deadline = time.monotonic() + budget
        while True:
            rows = runtime.catalog(timeout=max(0.001, deadline - time.monotonic()))
            if runtime is self._catalog_ready_runtime:
                return rows
            observed = {f"{row.get('providerID')}/{row.get('id')}" for row in rows}
            if self.custom_config.model_ids <= observed:
                self._catalog_ready_runtime = runtime
                return rows
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CatalogRefused("custom model catalog did not finish loading before the discovery timeout")
            # The companion can be ready before OpenCode publishes configured providers.
            time.sleep(min(0.1, remaining))

    def catalog(self, *, timeout: float | None = None) -> list[dict]:
        return self._runtime_catalog(self._ensure_runtime(), timeout=timeout)

    def list_models(self, *, timeout: float = 15.0) -> list[str]:
        return oc_catalog.custom_model_ids(self.catalog(timeout=timeout), self.custom_config.model_ids)

    def list_model_details(self, *, timeout: float = 15.0) -> list[dict]:
        return [row for row in oc_catalog.describe_models(self.catalog(timeout=timeout))
                if row["qualified_id"] in self.custom_config.model_ids]

    def select_model(self, model: str, *, records: list[dict] | None = None) -> dict:
        try:
            return oc_catalog.select_custom_model(
                self.catalog() if records is None else records, model, self.custom_config.model_ids
            )
        except oc_catalog.CatalogError as error:
            raise ModelRefused(str(error)) from None

    def _select_record(self, runtime, selected_model: str) -> dict:
        return self.select_model(selected_model, records=self._runtime_catalog(runtime))
