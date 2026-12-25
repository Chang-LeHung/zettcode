# zettcode-code-agents

Gateway plugin that adds **Gemini** as a text-only bot backend. Codex, Claude Code, and AGY gateway bots are now
built into ZettCode's external harnesses; see the gateway documentation for those.

## Installation

```sh
pip install "zettcode[code-agents]"
```

The web gateway runs Gemini as an owned bot, not as an entry on the legacy external-agent roster.

## Configuration

Set `GEMINI_API_KEY` or `GOOGLE_API_KEY` in the gateway server's environment. If both are set, `GOOGLE_API_KEY`
wins. The plugin uses Google's [`google-genai`](https://pypi.org/project/google-genai/) Python SDK and defaults to
`gemini-3.5-flash-lite`; the bot's model and system prompt settings override the default. A custom model must be a
Gemini text chat model. The model list offers current `gemini-*` text models that support `generateContent` (and the
`gemini-pro-latest`, `gemini-flash-latest`, and `gemini-flash-lite-latest` aliases), omitting retired IDs and
specialized models such as image, speech, audio, video, and embedding models.

Gemini does not use a workspace, a permission level, or a local command. It has no access to shell commands, local
files, MCP, or other tools. Pictures are not supported.

## Behavior

Gemini replies in the private chat or group where the gateway user sent the prompt. In a group, it answers only
prompts from its gateway user; it does not answer messages from other bots. Each running bot remembers a separate
in-memory history per private chat and group: up to eight successful turns per chat and 16 recently used chats, with
at most 4,096 characters of each prompt and reply kept for future context. Prompts, system instructions, and recent
context for that chat are sent to the Gemini Developer API. This context is lost when the bot stops and is not
restored from the broker's chat transcript. A group deleted and recreated under the same name starts a fresh history.

If a request fails, the bot stays alive and replies with a safe message: a missing or rejected key, an unavailable
model, a rate or quota limit, a temporary outage, a timeout, or a network failure. Failed turns are not remembered.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `GEMINI_API_KEY` | unset | Gemini Developer API key. |
| `GOOGLE_API_KEY` | unset | Alternative API key; wins over `GEMINI_API_KEY` when both are set. |
| `ZETTCODE_CODE_AGENTS_QUEUE` | `4` | Turns waiting per bot before new prompts are refused as busy. Read when the bot starts. |
| `ZETTCODE_CODE_AGENTS_TIMEOUT` | `900` | Seconds one Gemini request may take before it is reported as timed out. Read when the bot starts. |
