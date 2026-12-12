# External reasoning effort

The harness contract separates discovery/idle acknowledgement from `open`. Foreground discovery sends no model prompt;
confirmation must be bounded to the model, workspace/profile and existing vendor handle. The next `open` revalidates
and confirms the saved value before the host appends a user turn. An adapter unable to do that should not opt in.
The host does not interpret level IDs, use a native fallback, or mutate live daemon settings.

- **Codex 0.174:** `model/list` supplies `supportedReasoningEfforts` per configured model. A draft choice uses an
  ephemeral thread for `thread/start` acknowledgement. An existing conversation uses `thread/resume` with the exact
  ID; both report `reasoningEffort` for the requested `config.model_reasoning_effort`. `turn/start` explicitly sends
  that level to the same thread. In a local Responses fixture, the real runtime sent only two model requests (low then
  high), and the second included the original prompt and answer.
- **Claude Agent SDK 0.2.190 (unsupported):** `initialize` supplies `supportsEffort` and `supportedEffortLevels`,
  but startup `--effort` has no exact readback and can silently fall back. The built-in `/effort` command returns an
  exact-looking local result even on an alternate model profile that reports `per_turn_effort_active: false`.
  On a persistent connection it also appends user-role command and caveat rows to the vendor transcript; a real
  local Messages fixture saw the command marker in provider-bound context. `--no-session-persistence` preserves
  an existing transcript in a probe, but cannot apply the setting to the next persistent connection. Do not enable
  this capability until there is a verified, profile-aware application with exact acknowledgement and no context
  injection.
- **Antigravity CLI 1.5.30 (follow-up, after its adapter lands):** ACP reports a select `configOptions` row with
  `id: thought_level`, `currentValue`, and choices; `session/set_config_option` with an invalid option failed with
  `-32602`. Read the effort row after selecting the specific model, not from the initial session's default. A real
  `session/new` → config write → `session/close` with no prompts was nevertheless resumable from a fresh process.
  A scratch session that changes its model is therefore not a no-durable-state probe. To enable selection before the
  first prompt, either find a supported nonpersistent discovery API or explicitly bind that first real vendor ID
  and reuse it; do not repeatedly create throwaway conversations. Require an exact post-write `currentValue` for
  the selected model and verify reapplication on a fresh-process resume before enabling the control.
