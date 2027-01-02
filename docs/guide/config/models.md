# Models and providers

ZettCode connects to any OpenAI-compatible endpoint (Chat Completions or Responses API) by default, or to Anthropic's Messages API when `anthropic = true`. There is no `provider` key—each `[[models]]` entry defines one connection.

## Switching models {#switching-models}

Run `/model` to open the model picker, or `/model <name>` to switch directly by display name or model ID:

![The /model picker: four configured native models (DeepSeek Pro marked as current, Claude Sonnet 4.5, GPT-5, local Qwen3 Coder) alongside built-in external harnesses (Claude Code, Codex, AGY)](/screens/models.svg)

- Selecting a model applies to **later** requests without interrupting an active turn or starting a new session.
- Each row shows its source (`file` or `plugin <host>`) and wire protocol. Installing `zettcode[models]` registers official models automatically when matching vendor keys are set in the environment (see [Plugins](/guide/extend/plugins)). A row marked `needs $VAR` requires exporting that variable and restarting.
- `/config` manages `config.toml` entries only; plugin-provided models appear in `/model`.

To use external harnesses (Claude Code, Codex, or Antigravity CLI) from `/model` in a fresh `/new` session, as background daemons, or as Gateway bots, see [External harnesses](/guide/external-harnesses/). Harness model catalogs are separate from `[[models]]`.

### Session restoration

Native sessions record the last model and reasoning level used on a completed turn. Resuming via `/resume`, `/fork`, or `zettcode -r` restores both:

- Running `/model` alone without sending a turn records nothing; `/btw` side questions record nothing.
- If the recorded model is no longer configured or its name is ambiguous, ZettCode keeps the current model and notifies you.
- If the recorded reasoning level is unsupported by the active model, ZettCode clamps to the nearest supported level without altering the saved session record.

## Reasoning effort {#reasoning-effort}

Run `/effort` (or `/effort <level>`) to set how much reasoning the model performs before answering:

![The /effort panel: eight levels on one rail, the knob on medium, and what that level means under it](/screens/effort.svg)

| Level | Use case |
| --- | --- |
| `off` | Request no deliberate reasoning (subject to endpoint support). |
| `minimal` | Minimal reasoning tokens, fastest. |
| `low` | Quick answers for small edits. |
| `medium` | Default balance. |
| `high` | Deeper reasoning on complex problems. |
| `xhigh` | Extended reasoning on hard problems. |
| `max` | Highest budget the provider accepts. |
| `ultra` | Maximum requested level; availability depends on endpoint. |

Use `←` / `→` to move the knob and `Enter` to apply (`Esc` cancels). The level persists with the session, not in `config.toml`. On Chat Completions, `/effort off` omits `reasoning_effort` rather than sending provider-specific thinking toggles. On Anthropic (`anthropic = true`), `/effort` maps to a thinking budget (`off` disables thinking).

For external harness `/effort` support (Codex and Antigravity CLI; Claude Code manages effort itself), see [Interactive external harnesses](/guide/external-harnesses/foreground).

### Restricting reasoning levels {#reasoning-levels}

If an endpoint rejects certain levels, declare the allowed subset on the model entry:

```toml
[[models]]
model = "deepseek-v4-pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80
reasoning_efforts = ["low", "high", "max"]
```

When `reasoning_efforts` is set:

- `/effort` lists only those levels and rejects unlisted values.
- Switching models with `/model` clamps the active effort to the nearest allowed level (ties pick the lower level). Switching back does not restore the previous value.
- Subagents (`task` tool) clamp their profile defaults (`explore`: `low`, `coding`: `medium`, `reasoning`: `high`) to the active model's allowed list.

## Configuring providers {#configuring-providers}

### OpenAI-compatible and DeepSeek {#openai-compatible}

Create `~/.zettcode/config.toml` with a `[[models]]` entry. This example connects to DeepSeek over Chat Completions:

```toml
[[models]]
model = "deepseek-v4-pro"             # API model id, not a friendly label
display_model = "DeepSeek Pro"        # name in the header and /model picker
token = "sk-..."                      # replace with your DeepSeek API key
base_url = "https://api.deepseek.com"  # API root, not the chat website
responses_api = false                 # Chat Completions, not /responses
multimodal = false                    # Pro is text-only
context_window = 1000000               # token limit; check the endpoint's reference
compact_percent = 80                  # summarize at 80% of that limit
```

`base_url` is the API root to which ZettCode appends `/chat/completions`, `/responses`, or `/v1/messages`. If you accidentally include that trailing route, ZettCode strips it while preserving any gateway prefix. DeepSeek does not require `/v1`; most other OpenAI-compatible services do.

When `multimodal = false`, attaching images is refused locally and the model uses `read_file` (text-only) instead of `read`. Setting `multimodal = true` does not add vision to a text-only model.

::: warning Keep credentials private
Replace `sk-...` with a real API key. Never commit keys to Git or share them in screenshots or bug reports. On macOS/Linux, restrict file permissions with `chmod 600 ~/.zettcode/config.toml`.
:::

### Anthropic {#anthropic}

Set `anthropic = true` to call Anthropic's Messages API:

```toml
[[models]]
model = "claude-sonnet-4-5"              # API model id, not a friendly label
display_model = "Claude Sonnet 4.5"      # name in the header and /model picker
token = "sk-ant-..."                     # replace with your Anthropic API key
anthropic = true                         # Messages API, through Anthropic's SDK
# base_url = "https://api.anthropic.com"  # uncomment for a gateway or proxy
context_window = 200000                  # this model's window; check its model page
compact_percent = 80                     # summarize at 80% of that limit
multimodal = true                        # Claude accepts images
```

`base_url` defaults to `https://api.anthropic.com` and `token` falls back to `ANTHROPIC_API_KEY`. Do not combine `anthropic = true` with `responses_api = true` or `chat = true`—ZettCode refuses conflicting protocol flags at startup.

### Keeping API keys in environment variables {#api-keys}

Omit `token` from a model entry and export the key in the launching shell:

::: code-group

```bash [macOS / Linux]
export OPENAI_API_KEY="your-deepseek-api-key"
zettcode
```

```powershell [Windows]
$env:OPENAI_API_KEY = "your-deepseek-api-key"
zettcode
```

:::

OpenAI-compatible entries always fall back to `OPENAI_API_KEY` (even for DeepSeek); `anthropic = true` entries fall back to `ANTHROPIC_API_KEY`. ZettCode does not expand `${VAR}` inside TOML strings or read `DEEPSEEK_API_KEY` for file entries. If multiple entries omit `token`, they share the same environment variable; use per-entry `token` values or separate `ZETTCODE_CONFIG` files for distinct credentials.

### Multiple models {#multiple-models}

Add one `[[models]]` table per connection. Entries do not inherit keys from earlier entries, and every entry must have a unique shown name (`display_model`, defaulting to `model`):

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80
multimodal = false

[[models]]
model = "deepseek-flash"
display_model = "DeepSeek Flash"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
compact_percent = 80
multimodal = true
```

ZettCode selects the first entry at startup (or the first plugin-provided model if `config.toml` defines none). Switch mid-session with `/model DeepSeek Flash`.

## Model capabilities and limits {#capabilities-and-limits}

### Web search {#web-search}

Set `web_search = true` to enable provider-hosted web search. The endpoint executes the search; ZettCode makes no search requests itself. Override the tool type string with `web_search_name` if a gateway expects a different name:

| Protocol / endpoint | Default `web_search_name` |
| --- | --- |
| Chat Completions or Responses API | `web_search` |
| Anthropic Messages API (`anthropic = true`) | `web_search_20260318` |
| DeepSeek Anthropic-compatible endpoint | `web_search_20250305` |

```toml
[[models]]
model = "claude-sonnet-4-5"
anthropic = true
web_search = true

[[models]]
model = "deepseek-v4-flash"
base_url = "https://api.deepseek.com/anthropic"
anthropic = true
web_search = true
web_search_name = "web_search_20250305"   # optional: already the default
```

**DeepSeek supports hosted web search only over its Anthropic-compatible endpoint.** Setting `web_search = true` on a DeepSeek entry without `anthropic = true` is rejected at load time, in `/config`, and over HTTP.

If a provider closes a reply before returning a search tool result (for example, hitting a search loop limit), the live transcript marks the call incomplete (`The provider did not report what this call returned`) and omits that unfinished block from saved session history.

### Reply output limit {#max-tokens}

`max_tokens` sets the per-reply output token budget (default: `64000`):

```toml
[[models]]
model = "gpt-5"
token = "sk-..."
max_tokens = 32000
```

- When a reply hits the output limit, ZettCode reports the cutoff; run `/continue` to resume.
- `max_tokens` is capped at `context_window` when sent, and shares the context window with the prompt. On reasoning models, thinking tokens count toward this budget.
- ZettCode maps the field per endpoint: `max_tokens` (Anthropic and OpenAI-compatible services), `max_completion_tokens` (OpenAI's own host), and `max_output_tokens` (Responses API).
- Set `max_tokens = 0` to omit the budget field and use the endpoint's default.

### Custom system prompt {#system-prompt}

Set `system_prompt` inside a `[[models]]` entry to replace ZettCode's built-in base instructions for that model. Project instructions (`AGENTS.md`), tool guidance, and `daemon spawn --system` roles still apply separately.

```toml
[[models]]
model = "gpt-5-mini"
system_prompt = """
You are a coding assistant working in {workspace}. Make focused edits and verify them with tests.
Today is {day}. The runtime is {python} on {os}. This is ZettCode {version}.
"""
```

Supported placeholders expand on the local machine when building the prompt:

| Placeholder | Value |
| --- | --- |
| `{day}` | Local date (`YYYY-MM-DD`). |
| `{workspace}` | Workspace path. |
| `{os}`, `{arch}` | Platform description and CPU architecture. |
| `{python}`, `{python_version}`, `{python_executable}` | Python implementation + version, version only, and interpreter path. |
| `{shell}` | `SHELL` environment variable, or `unknown`. |
| `{version}`, `{model}` | ZettCode version and selected API model ID. |

Unknown placeholders remain literal; escape literal braces as `{{day}}`. Do not put secrets in `system_prompt`.

### Child agent limits {#child-agents}

When `harness.subagent = true` (the default), the `task` tool delegates work to child agents with isolated contexts and session logs:

| Profile | Available tools |
| --- | --- |
| `explore` | `read`, `glob`, `grep` (read-only). |
| `reasoning` | None (reasons purely from the task prompt). |
| `coding` | `read`, `write_file`, `edit`, `bash`, plus your skills and MCP servers. |

`coding` children omit `task` (no nested subagents), the JIT harness, `ask_user`, `todo_write`, and session messaging (`list_sessions` / `send_message`, unless `harness.subagent_messaging = true`). Children inherit your active `/permission` level and `AGENTS.md` instructions. Raise or lower `harness.subagent_max_iterations` (default `512`) in `config.toml` to bound model calls per child task; see [Configuration reference](/guide/config/reference).
