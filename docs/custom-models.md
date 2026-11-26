# Custom OpenCode models

The `opencode-custom` profile uses models explicitly declared in an OpenCode V2
configuration. It is separate from `opencode-free`: custom models may incur
charges, and neither their pricing nor availability is inferred from a model name.

## Configure a model

Create a dedicated `opencode.jsonc`, or use an existing V2 configuration that
declares each model you want to use. A local OpenAI-compatible server example:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "local": {
      "name": "Local models",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:1234/v1",
        "apiKey": "local"
      },
      "models": {
        "coder": {
          "modelID": "your-server-model-id",
          "name": "My coding model",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"]
          },
          "limit": { "context": 32000, "output": 4096 }
        }
      }
    }
  }
}
```

Replace the endpoint and `modelID` with values your server accepts. Set the
capabilities and limits to those of your model; the numbers above are example
configuration values. The key `coder` is the selectable model ID, while
`modelID` is the ID sent upstream. Model IDs containing slashes work, for example
`company/organization/coder`. Provider IDs cannot contain slashes.

Add the file path to the active Hermes profile's `config.yaml`:

```yaml
plugins:
  entries:
    oc-free-provider:
      enabled: true
      settings:
        custom_config_path: /absolute/path/to/opencode.jsonc
        # Optional when opencode is already on the Hermes process PATH:
        # binary_path: /absolute/path/to/opencode
```

Merge this entry with your existing plugin settings. For a local development
installation, copy this checkout into `$HERMES_HOME/plugins/oc-free-provider/`
in a test profile, using a fresh destination, then run
`hermes plugins enable oc-free-provider`. A remote install of the upstream
repository will not include this checkout's uncommitted extension.
The binary requirement remains official OpenCode >= 2.3.0.

If Hermes reports `Unknown provider 'oc-custom'`, check
`hermes plugins list --plain --no-bundled`. The installed plugin must contain this
extension and be enabled in the profile you launch. Cloning or editing the
development checkout does not update an existing installation. Start a new
Hermes CLI process after replacing the installed plugin; for a running gateway,
use `hermes gateway restart` to load the updated provider code.

Then select **OpenCode Custom (native, may incur costs)** through `hermes model`,
or specify the provider and qualified model directly:

```bash
hermes --provider oc-custom -m local/coder
```

The model picker and context-length lookup use qualified IDs, so two providers
can each define a model named `coder`. Bare model names are refused for this
profile. Only explicitly listed, enabled models can run; an inherited catalog
entry or a model supplied by an unrelated provider cannot act as a fallback.

Initial discovery waits, within its timeout, for OpenCode to publish the declared
models. An incomplete startup catalog is reported as a discovery failure rather
than cached as an empty model list. Later requests still use fresh native metadata.

## Credentials

For a hosted API, keep the secret in an environment variable available to the
Hermes process and reference it from provider settings:

```jsonc
"settings": {
  "baseURL": "https://your-gateway.example/v1",
  "apiKey": "{env:MY_MODEL_API_KEY}"
}
```

Provider-level `env: ["MY_MODEL_API_KEY", "FALLBACK_KEY"]` is also supported:
the first non-empty variable supplies the API key when `settings.apiKey` is not
set. `{file:./key.txt}` reads a UTF-8 file relative to the source configuration;
absolute and `~` paths also work. Missing explicit references and configured
credential variables fail with a configuration error.

Only providers with explicitly declared models are imported from the `providers`
object. Other providers' inherited catalogs and credential references are ignored.
Source plugins, MCP servers, commands,
instructions, permission settings, top-level model defaults and other OpenCode
configuration are excluded. Credentials resolve into the private runtime's
configuration, which is written with mode `0600` inside a `0700` directory on
POSIX. Catalog metadata does not include keys, endpoints or provider settings.
No existing OpenCode login/account database is copied, and unrelated environment
variables are not forwarded to the child process. OAuth-only providers need a
separate integration; signing in to your usual OpenCode process is insufficient.

Changing imported provider definitions, the source path, a referenced credential
file or a referenced environment variable changes the custom runtime identity
and catalog cache key. The next
client uses the changed configuration. Existing in-flight clients keep their
configuration snapshot. Custom and free profiles have distinct native session
lanes.

## Transport limits

The native provider or model must select
`@opencode/ai/providers/openai-compatible`. The endpoint must return Chat
Completions SSE with a supported finish reason, `[DONE]`, and valid prompt and
completion token usage. Unsupported transports, disabled/deprecated models,
missing models and malformed completions are refused before executable tool
calls can reach Hermes.

OpenAI Responses, Anthropic Messages, Gemini, media input, incremental Hermes
streaming and generation controls remain unsupported. The custom profile does
not advertise an auxiliary model, because the existing generation-control
restrictions also apply here. Models without reported pricing are allowed only
through this explicit custom profile; `opencode-free` still requires verified
zero pricing and never reads `custom_config_path`.

### Routers that omit the terminal marker

Some Chat Completions routers close their SSE response after the final
`finish_reason` and token usage without sending `[DONE]`. The default policy
rejects these responses. After confirming this behavior for your router, enable
the custom profile's compatibility option in Hermes:

```yaml
plugins:
  entries:
    oc-free-provider:
      settings:
        custom_allow_eof_completion: true
```

This option normalizes only a clean EOF after `stop` or `tool_calls`, valid
prompt/completion token usage, and fully assembled JSON tool arguments with
their IDs and names. Missing finish metadata, missing or invalid usage, stream
errors, conflicting finish reasons, malformed tool arguments, and `length`
without `[DONE]` remain refused. The companion records `normalizedEof: true`
when it adds the terminal marker. The option applies to imported custom
providers in this Hermes profile; it does not affect `opencode-free`.
Changing it changes the custom runtime identity and catalog cache key.

The companion and tool translation are unchanged. Hermes continues to execute
tools and own approvals and canonical conversation history.

## Verification

From the repository root:

```bash
python -m unittest tests.test_catalog tests.test_custom tests.test_translation -v
```

Configuration and policy tests require no hosted service. The custom runtime
test uses an installed official OpenCode binary, the production companion and a
deterministic loopback Chat Completions server. It checks native discovery,
qualified selection, upstream `modelID`, API-key forwarding, a complete response,
private config permissions and exclusion of source plugins and catalog secrets.
The runtime test skips when no compatible official binary is installed.

See the repository README for the Hermes-dependent suite and its isolated
`HERMES_HOME` requirements. No test should change the active Hermes profile.
