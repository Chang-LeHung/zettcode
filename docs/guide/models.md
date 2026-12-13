# Models and context

ZettCode talks to any OpenAI-compatible endpoint: a hosted API, a gateway in
front of several providers, or a model running on your own machine. An entry can
ask for Anthropic's Messages API instead with `anthropic = true`. What it needs
to know is in [Configuration](/guide/config#models).

## Switching

`/model` opens a picker over the conversation. `Enter` selects for **later**
requests — the one already running is not disturbed — and the header shows the
new name immediately. `/model DeepSeek Pro` also works, matching either the display
name or the model id, for when you know exactly what you want.

![The /model picker: DeepSeek Pro marked as current, then Claude Sonnet 4.5, GPT-5 and a local Qwen3 Coder, each row naming where it came from and the API it speaks](/screens/models.svg)

Every row starts with where the model came from: `file`, or `plugin <host>` for one a plugin offers. The
suggestion menu after `/model ` carries the same source and the protocol beside each name. The `zettcode[models]`
extra adds one official model for each vendor key in the environment; see [Plugins](/guide/plugins#official-models). They are not in the
configuration file: the plugin describes the host, and the runtime reads the token from the environment
variable the plugin names, once, when it is built. A row that says `needs $ACME_API_KEY` is one whose
variable was not set at that moment: export it and start the session again. `/config` lists the file's
models only.

`/new` opens an unbound conversation. Before your first message, run `/model` to open the picker, or type
`/model` followed by a space and choose a suggestion with `Enter`. Both show which harness each model uses.
The first time you open either menu in a terminal workspace, ZettCode asks Claude Code which models you can select,
without sending a prompt. Both menus show the effective model when Claude Code reports one, alongside the alias if
it differs. This selects the conversation's main model, not the models Claude Code uses for titles or other
internal work. ZettCode saves the selected ID (which may be an alias), not the reported mapping. Changing
that alias in Claude Code can change which model it resolves to. Until the check finishes, or if it fails,
you can see **Sonnet**, **Opus**, and **Haiku** marked as fallback
aliases. Run `/model` without an argument to retry a failed check. If a selected fallback is no longer offered
before you send a message, choose again in `/model`.
To select a model directly, type its qualified alias, for example `/model claude-code:opus`. A bare name such as
`/model opus` still refers to a configured ZettCode model, if there is one.

After the first message, the harness is fixed. In a Claude Code conversation, both menus show only the
current model; selecting it leaves the conversation unchanged. Claude Code accepts text only. Use `/new`
to choose a different model or harness, or `/resume` to switch to another saved conversation. In a live
terminal, Claude Code uses its native tool set and permissions. ZettCode can show
[`AskUserQuestion` prompts](./interface#claude-code-questions) and supported
[tool, shell, or workspace file approvals](./interface#external-harness-approvals) (including attributed subagent
requests marked `Subagent: <tool>`) in separate panels.

### Use Codex in the terminal

Open `/new`, then `/model`, and choose a **Codex** row. The picker asks the bundled
Codex App Server for its actual catalog without sending a prompt. You can also select a reported model by its
qualified ID, for example `/model codex:gpt-6.2-sol` if that model is offered. ZettCode uses your local Codex
provider configuration, not your ZettCode model token. ChatGPT sign-in is one option. A Responses API provider
configured in Codex with `requires_openai_auth = false` can also work without ChatGPT sign-in. ZettCode neither
runs `codex login` nor gates sessions on `codex login status`; the selected provider must complete an App Server
turn. If no models are shown, check your Codex setup and reopen `/model` to retry.

Codex accepts text. New terminal conversations default to **workspace-write** on supported POSIX hosts and
**read-only** elsewhere, with **Default** collaboration mode on both. A normal write inside the workspace doesn't
need approval in workspace-write mode. Read-only can still read files outside the workspace where the sandbox
allows it. Before sending your first message, you can choose the sandbox and collaboration mode independently:

- `/codex workspace-write` (supported POSIX hosts only; Windows stays read-only because Codex's Windows sandbox
  requires separate platform setup) allows workspace writes. A supported command escalation
  shows the full command and working directory in a local panel. Choose **Deny** or **Allow once**. The latter
  runs that specific command outside its normal sandbox; it does not grant Full access or save a rule.
- `/codex plan` enables Plan mode with local question panels. Answer every question or press Esc to decline
  the whole batch. Plan does not change the sandbox.

Use `/codex read-only` to opt out of writes, `/codex default` to leave Plan mode, or `/codex` to check the
current modes. Resuming a session keeps both selections; use `/new` to change them. These panels never go
through `/inbox`, and native shell permissions and daemon settings do not apply. Sandbox network access is off.
ZettCode disables configured MCP servers and native Codex extensions that lack once-only approval callbacks (hooks,
plugins, apps, browser/computer use, multi-agent, and Default-mode questions) without editing Codex's configuration,
and refuses to open a session if it cannot verify the disables. If Codex cannot safely open workspace-write (for example, because it finds
inherited execution rules), ZettCode reports the reason without sending your message or falling back. To proceed
read-only after a refused first open, run `/codex read-only` in the same draft. This restores your saved message
in the composer; press Enter to resubmit it.
Do not change Codex configuration while a session is opening.
Esc or Ctrl-C dismisses a review panel, or interrupts a turn
when no panel is open. Interruption does not undo work already done.

### Use Antigravity CLI in the terminal

On macOS or Linux, install Antigravity CLI 1.5.30, sign in with `agy` itself, and make `agy` available on `PATH`
(or install it at `~/.local/bin/agy`). Start a new conversation with `/new` and select an **Antigravity CLI (Auto)**
model in `/model`. The picker asks AGY for its model list without sending a prompt. This opens and closes a vendor
session and may leave an empty conversation in AGY's history. ZettCode does not sign you in or pass your ZettCode
model token to AGY.

**Auto is AGY's permission mode, not ZettCode's shell sandbox.** AGY can run tools without asking ZettCode and
uses its own configuration and login. If AGY does ask, the terminal presents an approval panel with **Deny** and
**Allow once**. The panel shows what AGY reported; for example, AGY may not report a command's effective working
directory or sandbox status. Native structured questions also open a local panel. Neither panel sends a request to
`/inbox`; that is where [AGY daemons](./daemons#run-an-antigravity-cli-daemon) ask. Do not choose Allow once if the
reported information is not enough to assess the action.

AGY accepts text. With the broker connected, it can exchange ordinary text messages with other sessions using its
ZettCode messaging tools. These tools do not give AGY the broker credentials. Esc or Ctrl-C can request interruption
while a turn is running; already completed actions are not undone.

### Resume a saved conversation

`/resume` lists native and interactive external sessions in the current workspace, with the harness and model on
external rows. It does not list external daemon conversations. Choose a row or pass its full local ID to
`/resume`. From a shell, `zettcode --resume SESSION -w DIR` (or `zettcode resume SESSION -w DIR`) opens either
kind of saved interactive session in that workspace. The command line requires an ID; use `/resume` inside
ZettCode to browse. The terminal prints a command to reopen the saved session when you exit.

Reopening an external session shows the latest 200 recorded events without starting Claude Code. At the top,
scroll up again or press Page Up to load the preceding events. Loaded history stays visible in this view.
Your next message uses the saved harness, model, and vendor resume handle. If the adapter or vendor conversation
is unavailable, the message fails rather than starting a native conversation.

Each model keeps its own token, endpoint, and window, so switching between a
local server and a hosted one is one keystroke rather than an edit and a
restart.

For example, configure `DeepSeek Pro` and `DeepSeek Flash` with the
[two-model example](/guide/config#configuring-more-than-one-model), then try:

```text
/model DeepSeek Pro
Explain the trade-offs in this module before making changes.
/model DeepSeek Flash
Read this screenshot and describe the error message.
```

The screenshot request needs an attached image and a model configured with
`multimodal = true`. Choosing a model does not attach an image for you. The
conversation remains the same when you switch; use `/new` for a clean start.

## Reasoning effort

`/effort` picks how much the model should think before answering:

![The /effort panel: eight levels on one rail, the knob on medium, and what that level means under it](/screens/effort.svg)

| Level | What it is for |
| --- | --- |
| `off` | Request no deliberate reasoning, subject to the endpoint's support. |
| `minimal` | A token of thought, fastest. |
| `low` | Quick answers for small edits. |
| `medium` | The default balance. |
| `high` | More thought on hard problems. |
| `xhigh` | A long think on hard problems. |
| `max` | The highest budget the provider accepts. |
| `ultra` | Highest requested level; availability depends on the endpoint. |

`←` and `→` slide the knob one level and the name over it follows; nothing changes until `Enter`, which applies the
level to later requests, and `Esc` leaves the level as it was. The choice is recorded with the session: resuming that
session puts the level back.
It is not a setting in `config.toml` — a new session starts at the configured `reasoning_effort`.
For example:

```text
/effort low
Explain what this regular expression matches.
/effort high
Review this locking code for deadlocks and races; do not edit it yet.
```

The endpoint decides the actual reasoning budget. Not all endpoints support
all levels, and a gateway may reject an unsupported value rather than map it.
DeepSeek documents its current mapping in
[Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode).
In this client, Chat Completions with `/effort off` omits `reasoning_effort`;
it does not send DeepSeek's separate `thinking` toggle, so it is not a guarantee
that a provider with thinking enabled by default will disable it.

### External harnesses

After selecting a Codex model, open `/effort`. The choices come from the model and provider in Codex's App Server
catalog, not the native list above. AGY also supports `/effort`, using the levels it reports for the selected model.
Opening the picker on a fresh AGY session binds the chosen model and opens its vendor conversation without sending
a message; the first turn reuses that conversation. An adapter that cannot confirm an exact level does not get a picker.
This includes Claude Code: its model catalog lists levels, but ZettCode cannot confirm and apply them without
adding a command to the model's conversation context.

Choose an effort before the first message or between turns. A confirmed choice before the first message saves the
local model and harness selection without sending a message. Later changes apply to the same conversation and do
not regenerate earlier answers. `/resume` keeps the saved choice. If the vendor no longer accepts it, the next
message is not sent; reopen `/effort` and choose a supported level. Wait for a running turn to end before changing it.

## What a native session restores {#what-a-session-restores}

A session records the model and reasoning level it last used. Resuming it — `/resume`, `/fork` or `zettcode -r` —
switches back to both, and the conversation says so.

- Switching with `/model` alone records nothing; a turn on it does. A `/btw` side question records nothing.
- A session with no record keeps the model selected when you open it.
- If the recorded model is no longer configured, or two entries share its name, ZettCode stays on the current model
  and says so.
- A level the current model does not take moves to the nearest one it does; the session's own record is unchanged.
- A daemon's `--effort` applies to that process, not to the session.

## The context window

Every model has a limit on how much it can read at once, and ZettCode keeps a request inside it: `ctx 34.0%` in
the status line is how full it is, `/context` is the whole picture, and the request is compacted before it can
overflow, at `compact_percent` of the window. Setting the window and the trigger is in
[Configuration](/guide/config#models).

What each number on `/context` means, where the tokens go, what compaction costs and how to keep a request small
are in [The context window](/guide/context). Two things worth knowing here:

- The status line's `ctx` is the request as a share of the **window**; a `/context` row is a source as a share of
  the **request**. They are different denominators and a row can be 60% of one and 30% of the other.
- `compact_percent` is a fraction of the window, not of what is left: at 80%, a 200,000-token window is compacted
  from 160,000.

## Reading the status line {#reading-the-status-line}

`↑18.4k ↓900 · 71.2% cached · 74 tok/s · ctx 12.3%` — in order: tokens sent,
tokens generated, the share of the input the provider served from its cache,
generated tokens per second, and how full the window was on the
newest request. Input/output totals accumulate across the session; context
occupancy is a snapshot, not an accumulated percentage.

| Field | How to read it |
| --- | --- |
| `↑` / `↓` | Cumulative input and output tokens reported by the provider. Repeated context counts as input each time it is sent. |
| `cached` | Cumulative cache-hit input tokens ÷ cumulative input tokens. 60,000 hits out of 100,000 input tokens is `60.0%`. Left out when the provider reported no cache read, which is not the same as a miss. |
| `tok/s` | The provider's output tokens divided by the time from the first token of the reply to its end; not the wait for the first token, nor the time spent on tools, approvals, or reading the answer. The tokens that arrived with the first token are counted, so the figure reads a little high. |
| `ctx` | Latest context occupancy relative to the selected model's configured window. When a provider reports no input tokens, the last figure it did report plus everything appended since is measured instead. |

An endpoint that does not report cache-hit usage cannot provide a meaningful
hit-rate measurement here. These statistics are not a bill; check the
provider's dashboard for charged usage.

The cache figure is worth understanding, because it is where time and money go.
Providers cache a *prefix* of the request: if the beginning of a request is
byte-for-byte identical to the previous one, that part is billed and served more
cheaply. That is why the system prompt carries the date and not the time,
project instructions are read in a fixed order, and `/context` is safe to open
between turns — a stable prefix helps reuse cached input. There is no universal
"good" percentage: model switches, compaction, changing tool definitions, and
the provider's cache lifetime can all lower it. Newly generated output can only
become cached input when a later request sends it back.
