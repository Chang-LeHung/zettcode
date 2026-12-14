# Configuration

ZettCode reads `~/.zettcode/config.toml` at startup. Start with one working model connection and omit optional sections to keep their defaults.

<DocCards :items="[
  { title: 'Models & providers', description: 'Switch models, tune reasoning effort, and configure OpenAI-compatible, DeepSeek, or Anthropic endpoints.', link: '/guide/config/models' },
  { title: 'Context & usage', description: 'Inspect context window breakdown with /context, tune compaction, and track workspace totals in /usage.', link: '/guide/config/context-and-usage' },
  { title: 'Instructions & memory', description: 'Set project rules with AGENTS.md and enable cross-session workspace memory.', link: '/guide/config/instructions-memory' },
  { title: 'Themes & UI', description: 'Choose built-in or custom colour palettes, customize the status line, and configure the terminal pet.', link: '/guide/config/themes-and-ui' },
  { title: 'Configuration reference', description: 'Complete annotated config.toml defaults, every model key, optional settings, and environment variables.', link: '/guide/config/reference' }
]" />

## Files and precedence {#files-and-precedence}

| File | Purpose | When changes take effect |
| --- | --- | --- |
| `~/.zettcode/config.toml` | Model connections and optional features | Restart ZettCode (entries edited via `/config` apply immediately). |
| `~/.zettcode/.ztrc` | Preset CLI arguments, one per non-blank line | Next session start. |
| `~/.zettcode/plugin-cli.json` | Cache of plugin CLI declarations | Refreshed in background (synchronously for `prompt`, `doctor`, `--dry-run`, `daemon spawn`). Used on next start. |
| `~/.zettcode/theme.toml` | Custom colour overrides layered over the active palette | Restart; `/theme` switches palettes live. |
| `~/.zettcode/themes/<name>.toml` | Named custom palettes | Next time `/theme` is opened. |
| `~/.zettcode/mcp.json` | User-level MCP tool server definitions | Restart after editing. |
| `AGENTS.md` | Project instructions in or above the workspace | Re-read on every request. |

`~` is your home directory (`C:\Users\<name>` on Windows). Configuration is separate from the workspace: launch with `zettcode -w /path/to/project` or run `zettcode` inside the project directory. Relative workspace paths resolve from the launch directory.

### CLI presets (`.ztrc`)

`~/.zettcode/.ztrc` prepends options to your session command line, one argument per line, so flags passed on the command line override it. Blank lines and `#` comments are ignored. Quotes are not parsed as shell syntax, so a path with spaces stays on one line. Only options belong in `.ztrc`—a positional command causes the file to be ignored. It applies to session starts only, not `daemon`, `broker`, `gateway`, or `plugin`.

### Overriding the config file

Set `ZETTCODE_CONFIG` to load an alternate configuration file without modifying `~/.zettcode/config.toml`:

::: code-group

```bash [macOS / Linux]
ZETTCODE_CONFIG="$HOME/.zettcode/deepseek.toml" zettcode -w /path/to/project
```

```powershell [Windows]
$env:ZETTCODE_CONFIG = "$HOME/.zettcode/deepseek.toml"
zettcode -w C:\projects\api
Remove-Item Env:ZETTCODE_CONFIG
```

:::

The selected file **replaces** the default config completely; the two files are not merged.

## Interactive setup with `/config` {#interactive-setup}

Run `/config` to add, edit, or remove models in `config.toml` without leaving the terminal:

```text
Models
~/.zettcode/config.toml
 ▸ 1. DeepSeek Pro (current)   deepseek-v4-pro · chat · https://api.deepseek.com
   2. DeepSeek Flash           deepseek-flash · chat · https://api.deepseek.com
   + Add a model               choose the API, then the model
```

Select **Add a model**, choose the API protocol (`chat`, `responses`, or `anthropic`), and fill out the single-page form:

![The form /config asks for a model with: the model id, token, address, shown name, context window and the point it compresses at, each in a box](/screens/config-form.svg)

- **Navigation:** `Tab` / `↓` and `Shift-Tab` / `↑` move between fields; clicking any box focuses it. `Enter` saves all fields at once; `Esc` steps back without writing.
- **Required fields:** Only **Model id** is required. Leave **Token** empty for local servers (Ollama, LM Studio, vLLM) or to fall back to `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`.
- **Token privacy:** Tokens display as bullets and are never shown again in `/config` or `/config list`. When editing an existing model, leave **Token** empty to keep the current value.
- **Switches and actions:** Use `←` / `→` or `Space` to toggle **Images** (`multimodal`), **Web search** (`web_search`), and **API**. Choose **Use this model** to save and switch immediately, or **Remove** to delete the entry.

### One-line `/config` commands

Pass flags directly to skip the interactive prompts for those fields:

```text
/config add --model deepseek-chat --token sk-... --url https://api.deepseek.com
/config add --api anthropic --model claude-sonnet-4-5          # opens the form for remaining fields
/config add --api chat --url https://llm.example/v1 --model big --token sk-... --context 1m --compact 60
/config remove 3                                               # or by name: /config remove "My model"
/config list                                                   # lists models and limits, never tokens
```

| Option | Meaning |
| --- | --- |
| `--model ID` | API model identifier. |
| `--token KEY` | API credential. Omit to enter it via the hidden prompt or leave empty. |
| `--url URL` | Endpoint API root. Omit to use the protocol default. |
| `--api chat\|responses\|anthropic` | Wire protocol (defaults to `chat`). |
| `--name SHOWN` | Display label for the header and `/model` (`display_model`). |
| `--multimodal` | Enable image input. |
| `--context TOKENS` | Context window size (`200000`, `200k`, `1m`; minimum 1,000). |
| `--compact PERCENT` | Compaction threshold percentage (`75` or `75%`; above 0 up to 100). |
| `--temperature T` | Sampling temperature (`0`–`2`; `0`–`1` for `anthropic`). |
| `--web-search` | Enable provider-hosted web search (DeepSeek requires `--api anthropic`). |
| `--search-tool TYPE` | Override the hosted search tool type (implies `--web-search`). |

::: tip Avoid passing `--token` in the command line
Commands entered in the composer remain in in-memory history (`↑`) until you quit. Omit `--token` and enter the key in the hidden form field instead.
:::

### How `/config` edits `config.toml`

- Modifies only `[[models]]` tables; other tables, layout, and comments outside edited entries are preserved.
- Validates the resulting file before writing; on error, nothing is changed.
- New and edited models take effect immediately without restarting. Removing the active model switches to a neighbour; the last remaining model cannot be removed.
- New files are created with owner-only permissions. Inline `models = [ ... ]` arrays are not rewritten automatically and must be edited by hand.

## Checking the connection {#checking-the-connection}

Startup validation (and `zettcode --dry-run`) checks TOML syntax, types, and key names only—it does **not** contact any API. To test every configured model end to end, run:

```bash
zettcode doctor
```

`zettcode doctor` sends one short prompt to each model in your configuration and prints whether it answered, its latency, or the failure reason. It exits with status `1` if any model fails.

If your first request fails:

1. Verify `model` matches an exact model ID accepted by the endpoint.
2. Verify `base_url` matches the provider's API root (including whether it requires `/v1`).
3. Verify the API key belongs to that endpoint and the account has API credit.
4. Verify the protocol (`chat`, `responses_api`, `anthropic`) and `multimodal` flag match the endpoint.

To test a DeepSeek endpoint directly outside ZettCode:

::: code-group

```bash [macOS / Linux]
curl https://api.deepseek.com/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -d '{"model":"deepseek-v4-pro","messages":[{"role":"user","content":"Reply with OK."}]}'
```

```powershell [Windows]
$headers = @{ Authorization = "Bearer $env:OPENAI_API_KEY" }
$body = @{
    model = "deepseek-v4-pro"
    messages = @(@{ role = "user"; content = "Reply with OK." })
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Uri "https://api.deepseek.com/chat/completions" `
    -Method Post -Headers $headers -ContentType "application/json" -Body $body
```

:::

This sends a small billable API call. Never paste authorization headers or shell history into bug reports.

## Common configuration mistakes {#common-mistakes}

| Symptom | What to check |
| --- | --- |
| `No models configured` | Add a `[[models]]` entry via `/config` or `config.toml`, or export a vendor key for the `models` plugin (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `ZAI_API_KEY`). |
| `Missing token for model ...` | Set `token` in the model entry, or export `OPENAI_API_KEY` (`ANTHROPIC_API_KEY` for `anthropic = true`) in the launching terminal. Placeholder strings fail later at the API. |
| `Unknown config keys ...` | Check key spelling against the [Configuration reference](/guide/config/reference). For example, use `model`, not `model_name`. |
| `must be bool` / `must be int` | Use unquoted TOML literals: `true`, not `"true"`; `1000000`, not `"1000000"`. |
| `Invalid config file ...` | Fix TOML syntax (quotes, table headings, duplicate keys) at the line reported by the parser. |
| `cannot use both APIs` | Remove either `anthropic` or `responses_api`; an entry can use only one protocol. |
| `HTTP 401` / `HTTP 403` | Check `token` or the environment variable for that entry's API. |
| `HTTP 404` | Check `model` and `base_url` against the provider's API documentation. |
| `HTTP 429` / `HTTP 5xx` | Provider rate limit or outage. ZettCode already retried before reporting the error. |
| `Processing` with `nothing from the model for …` | Normal during long reasoning passes; press `Esc` to interrupt if stalled. |
| API rejects model or protocol | Confirm the API model ID (not `display_model`) and protocol flag (`responses_api` or `anthropic`). |
| Image input is refused | Switch to a vision-capable model with `multimodal = true`. |

Restart ZettCode after manual edits to `config.toml`. For session, display, and MCP troubleshooting, see [FAQ](/guide/faq).
