# Configuration reference

Complete reference for `~/.zettcode/config.toml` keys, defaults, and environment variables.

## Complete `config.toml` defaults {#complete-defaults}

This is a single complete file with every optional setting shown at its default value. Replace `token` and remove any sections you do not need. Put top-level tables outside `[[models]]`—in TOML, keys belong to the most recent table heading.

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
anthropic = false              # true calls Anthropic's Messages API
responses_api = false
multimodal = false
context_window = 1000000
compact_percent = 80
max_tokens = 64000             # output token budget per reply; 0 uses endpoint default

[transcript]
max_entries = 1024             # visible conversation blocks, not terminal lines
mouse_scroll_speed = 1         # rows per wheel event
tips = true                    # show tip under Processing after 5s

[agents_md]
enabled = true                 # load AGENTS.md project instructions

[ask_user]
enabled = true                 # allow interactive question panel

[skills]
enabled = true
roots = []                     # extra skill directories searched before scope defaults
scope = "both"                 # "both", "workspace", or "global"

[mcp]
enabled = true
config = "~/.zettcode/mcp.json" # user MCP server definitions (JSON)
scope = "both"                 # "both", "workspace", or "global"

[compaction]
self = false                   # allow model self-compaction by default

[plugins]
enabled = true                 # load installed third-party plugins
disable = []                   # entry-point names to skip

[update]
enabled = true                 # background PyPI update checks

[ui]
# theme = "nord"               # startup palette name; unset follows terminal
# pet = "cat"                  # selected pet; unset defaults to cat
# pet_position = [1.0, 0.5]    # [x, y] in 0..1; updated when dragged

[statusline]
# Set any part to false to hide it (/statusline edits this table).
# ctx = false
# speed = false

[sessions]
enabled = true                 # register with local session broker for @name messaging

[shell]
network = false                # allow network access inside the `safe` sandbox

[harness]
subagent = true                # enable `task` tool and child profiles
subagent_max_iterations = 512  # max model calls per child task
subagent_messaging = false     # give `coding` child list_sessions and send_message
todowrite = false              # enable `todo_write` plan panel
jit = true                     # enable just-in-time Python tool harness
```

## Model keys (`[[models]]`) {#model-keys}

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `model` | string | Required | Non-empty API model ID accepted by the endpoint. |
| `display_model` | string | `model` | Display label in the header, `/model`, and session records. Must be unique across all entries (including fallback `model` IDs). |
| `token` | string | `OPENAI_API_KEY` (`ANTHROPIC_API_KEY` if `anthropic`), else none | API key for this endpoint. Non-empty file values override the environment. Omit for unauthenticated local servers. |
| `base_url` | string | `https://api.openai.com/v1` (`https://api.anthropic.com` if `anthropic`) | API root where ZettCode appends `/chat/completions`, `/responses`, or `/v1/messages`. Trailing route segments are stripped automatically. |
| `anthropic` | boolean | `false` | Use Anthropic's Messages API. Mutually exclusive with `responses_api` and `chat`. |
| `responses_api` | boolean | `false` | Use OpenAI Responses API instead of Chat Completions. Mutually exclusive with `anthropic` and `chat`. |
| `chat` | boolean | `false` | Explicitly select Chat Completions (already the default). Mutually exclusive with `anthropic` and `responses_api`. |
| `defer_loading` | boolean | `false` | Load MCP tools on demand via tool search. Requires `anthropic = true` or `responses_api = true` and endpoint/model support; rejected on Chat Completions. |
| `temperature` | number | Endpoint default | Sampling temperature (`0`–`2`; `0`–`1` for `anthropic`). Omit for reasoning models that reject temperature. |
| `multimodal` | boolean | `false` | Enable image input and the image-capable `read` tool (when `false`, uses text-only `read_file`). |
| `web_search` | boolean | `false` | Enable provider-hosted web search. DeepSeek entries require `anthropic = true`. |
| `web_search_name` | string | Protocol default | Override the hosted search tool type string sent to the endpoint. |
| `context_window` | integer | `128000` | Positive context window size in tokens. |
| `compact_percent` | number | `80` | Automatic compaction trigger (`> 0` and `<= 100`; decimals allowed). |
| `max_tokens` | integer | `64000` | Per-reply output token budget (`0` omits the field and uses the endpoint default). |
| `reasoning_efforts` | array of strings | All 8 levels | Allowed subset of `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`. |
| `system_prompt` | string | Built-in prompt | Replaces the base coding instructions for this model. Supports `{day}`, `{workspace}`, `{os}`, `{arch}`, `{python}`, `{python_version}`, `{python_executable}`, `{shell}`, `{version}`, `{model}`. |

## Optional settings {#optional-settings}

| Table / key | Default | Effect and constraints |
| --- | --- | --- |
| `transcript.max_entries` | `1024` | Positive integer. Caps visible transcript blocks in scrollback without deleting saved history or model context. |
| `transcript.mouse_scroll_speed` | `1` | Rows scrolled per mouse-wheel notch (`> 0` to `20`; fractions like `0.5` allowed). Capped at half a screen per frame. |
| `transcript.tips` | `true` | Show a rotating tip under `Processing` after 5 seconds. |
| `agents_md.enabled` | `true` | Load `AGENTS.md` from workspace and ancestor directories. |
| `ask_user.enabled` | `true` | Offer the interactive question panel tool. |
| `skills.enabled` | `true` | Discover and load skills. |
| `skills.roots` | `[]` | Extra skill directories searched in order before scope defaults (first matching name wins). Relative paths resolve from the workspace. |
| `skills.scope` | `"both"` | `"both"` (workspace then `~/.zettcode/skills`), `"workspace"`, or `"global"`. See [Skills and MCP](/guide/extend/skills-and-mcp). |
| `mcp.enabled` | `true` | Load configured MCP servers. Missing config file loads no servers. |
| `mcp.config` | `"~/.zettcode/mcp.json"` | Path to user-level MCP server JSON file. |
| `mcp.scope` | `"both"` | `"both"` (merges user and `<workspace>/.zettcode/mcp.json`, workspace wins conflicts), `"workspace"`, or `"global"`. |
| `compaction.self` | `false` | Default self-compaction setting for sessions without an explicit choice. |
| `ui.theme` | unset | Startup palette name (see [Themes and UI](/guide/config/themes-and-ui)). |
| `ui.pet` | unset (`"cat"`) | Active terminal pet name. |
| `ui.pet_position` | unset | `[x, y]` coordinates (`0.0`–`1.0`) for the pet; written when dragged. |
| `ui.max_fps` | `60` | Maximum terminal refresh rate in frames per second (`> 0` to `240`). |
| `ui.cpu_budget` | `0.5` | Base render CPU share (`> 0` to `1.0`) for interactive frames before throttling. |
| `ui.boost_cpu_budget` | `0.8` | Adaptive upper render CPU share (`>= ui.cpu_budget`, up to `1.0`) used when recent frames lag. |
| `ui.animation_cpu_budget` | `0.25` | Render CPU share (`> 0` to `1.0`) for animation-only frames. |
| `statusline.<part>` | `true` (except `pet`, `turn-calls`, `turn-tools`: `false`) | Show/hide header, status line, and turn-end parts: `app`, `session`, `handle`, `workspace`, `model`, `effort`, `state`, `mode`, `self-compact`, `tokens`, `cache`, `speed`, `ctx`, `keys`, `turn-time`, `turn-clock`, `turn-tokens`, `turn-cache`, `turn-calls`, `turn-speed`, `turn-tools`, `pet` (plus plugin `turn-*` parts). Unknown names fail validation. |
| `plugins.enabled` | `true` | Load installed third-party plugins. |
| `plugins.disable` | `[]` | Plugin entry-point names to skip. |
| `plugins.enable` | `[]` | Default-off plugin entry-point names to enable (for example, `["memory"]`). |
| `update.enabled` | `true` | Check PyPI in the background for newer releases (does not auto-install). |
| `sessions.enabled` | `true` | Register with the local session broker for `@name` messaging and `list_sessions` / `send_message` tools. See [Messaging](/guide/multi-agent/messaging). |
| `im.send_back` | `false` | Default automatic turn-end reply (`send_back`) for external IM bindings; per-connection `/connect` policy can override (`default` / `on` / `off`). |
| `shell.network` | `false` | Allow network access for commands inside the `safe` sandbox (`full` always has network). See [Approvals](/guide/terminal/approvals). |
| `harness.subagent` | `true` | Offer the `task` tool for child agents. |
| `harness.subagent_max_iterations` | `512` | Maximum model calls a single child agent may make per task. |
| `harness.subagent_messaging` | `false` | Grant `coding` children `list_sessions` and `send_message`. |
| `harness.todowrite` | `false` | Offer `todo_write` for the plan checklist panel. |
| `harness.jit` | `true` | Enable the just-in-time Python tool harness (runs in an isolated child process under the `safe` sandbox below `full`). See [Harness](/guide/terminal/harness). |
| `harness.use` | `""` | Library harness name shared across sessions (written by `/harness use`). |

Example fragment overriding scrollback, skill directories, and MCP:

```toml
[transcript]
max_entries = 256

[skills]
roots = [".zettcode/skills", "~/team-skills"]

[mcp]
enabled = false
```

Merge fragments into existing sections rather than repeating a table heading.

## Environment variables {#environment-variables}

| Variable | Effect |
| --- | --- |
| `ZETTCODE_CONFIG` | Path to a complete replacement config file. |
| `OPENAI_API_KEY` | Fallback API key for OpenAI-compatible entries without a non-empty `token`. |
| `ANTHROPIC_API_KEY` | Fallback API key for `anthropic = true` entries without a non-empty `token`. |
| `TIKTOKEN_CACHE_DIR` | Directory for cached tokenizer vocabulary (default: `~/.zettcode/cache/tiktoken`). |
| `ZETTCODE_REDUCED_MOTION` | Set to `1` to disable decorative sweep animations. |
| `ZETTCODE_BROKER_DIR` | Session broker state directory (default: `~/.zettcode/broker`). |
| `ZETTCODE_BROKER_IDLE` | Seconds the broker stays alive after the last session disconnects (default: `30`). |
| `ZETTCODE_INBOX_DB` | SQLite path for operator inbox notes, approval receipts, and bounded local reply history (default: `~/.zettcode/inbox.sqlite3`). |
| `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` | Standard proxy settings honored by the HTTP client. |

### Unsupported keys

Do not add `store`, `session`, `provider`, top-level `theme`, or `reasoning_effort` to `config.toml`. Sessions are always stored under `~/.zettcode/sessions`, resumed with `-r` / `/resume`, reasoning effort is set per session with `/effort`, and themes are configured under `[ui] theme` or `~/.zettcode/theme.toml`.
