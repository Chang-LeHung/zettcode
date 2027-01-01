# External reasoning effort

The harness contract separates discovery/idle acknowledgement from `open`. Foreground discovery sends no model prompt;
confirmation must be bounded to the model, workspace/profile and existing vendor handle. The next `open` revalidates
and confirms the saved value before the host appends a user turn. An adapter unable to do that should not opt in.
The host does not interpret level IDs, use a native fallback, or mutate live daemon settings.

Compatibility is negotiated by protocol/capability and a compatible vendor SDK range, not an exact vendor release:
AGY accepts any ACP v1 harness that reports an `agentInfo.version` (verified with 1.5.30 and 1.6.4), the Claude Code
adapter uses `claude-agent-sdk>=0.2.190,<0.3`, and Codex uses `openai-codex>=0.174,<0.200` (0.174 through 0.180 were
checked to keep the adapter-used generated types and transport seams unchanged). An unsupported protocol version,
unknown approval scope or new incompatible schema fails closed instead of widening permissions.

- **Codex 0.174+ (`openai-codex>=0.174,<0.200`):** `model/list` supplies `supportedReasoningEfforts` and
  `defaultReasoningEffort` per configured model, persisted onto `HarnessModel.efforts` in the SWR catalog cache so
  `/effort` opens instantaneously when warm. ZettCode adapts Codex's wire `"none"` onto canonical `"off"` in the UI and
  maps `"off"` back to `"none"` on the wire. A draft choice uses an ephemeral thread for `thread/start` acknowledgement
  when uncached. An existing conversation uses `thread/resume` with the exact ID; both report `reasoningEffort` for the
  requested `config.model_reasoning_effort`. `turn/start` explicitly sends that level to the same thread.
- **Claude Agent SDK 0.2.x (`>=0.2.190,<0.3`):** `initialize` (`get_server_info()`) supplies per-model `supportsEffort`
  and `supportedEffortLevels` (`low`, `medium`, `high`, `xhigh` on Opus 4.7, `max`), and `ClaudeHarness` adds `"off"`
  via `ClaudeAgentOptions(thinking={"type": "disabled"})` while passing non-`"off"` tiers through
  `ClaudeAgentOptions(effort=...)` (`--effort`). Both `effort_options()` and `open()` validate the requested level
  against the selected model's `get_server_info()` profile (rejecting effort on non-reasoning models such as `haiku`,
  where `supportsEffort` is `false` and the TUI hides `/effort`) and never inject a built-in `/effort` slash command
  into model context.
- **Antigravity CLI ACP v1 (1.5.30 and 1.6.4 verified):** ACP's `thought_level` select control supplies the choices and exact `currentValue` for
  the selected model. A configured `session/new` is durable even without a prompt, so AGY advertises `bound_effort`,
  not `select_effort`. Opening the picker in a new session binds the actual vendor ID; the picker does not save an
  effort. A typed first choice binds the handle and saves the effort only after confirmation and close. Later choices
  reopen the same handle and reapply model, effort and Auto. The first prompt also resumes that handle and can
  register turn-scoped MCP tools on resume. No discovery or selection sends a prompt. On 1.6.4, `discover_models`
  returned the eight advertised models and `discover_input` the live ACP commands; fresh and resumed opens confirmed
  `gemini-4-carbon` + `high` in order and kept the same handle.

## Daemons and the gateway

A daemon confirms its explicit or saved effort before accepting messages (EE3), and the gateway does not interpret the
level either: `POST /api/daemons` accepts at most a single token of at most 64 characters as a harness's `effort`,
refuses it for a harness whose capabilities offer no effort at all, and leaves acceptance to the adapter's open. The
New bot form has no effort field for a harness bot; its effort picker belongs to native roles and is checked against
the chosen native model. Restart forwards the daemon record's `effort` unchanged. `collaboration_mode` is independent
of effort: the gateway accepts `default` or `plan`, forwards only `plan` (so an omitted or `default` value leaves the
daemon's own default), and refuses `plan` for a harness whose catalog does not advertise it; restart preserves
`plan`.

## Permission defaults

Permission defaults are independent of effort and never change a saved level on resume. New external daemons and
foreground sessions start in Claude Code Auto (`operator_approval` → vendor `permission_mode="auto"`), Codex
`workspace-write` with `approvalsReviewer="auto_review"` ("Approve for me") on POSIX (read-only uses
`approvalPolicy="never"`, Plan questions stay unchanged), and AGY Auto (its only daemon mode). A separately
confirmed Full access changes only the active connection's approvals/sandbox — Claude Code's session-scoped
`bypassPermissions` update, Codex's later no-approval danger-full-access turns, or AGY's connection-local auto-allow —
and is never carried across resume or restart, so the saved effort is unaffected.
