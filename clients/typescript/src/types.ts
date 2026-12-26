/** What the server sends and accepts: the wire format of `zettcode-server`, in TypeScript. */

/**
 * The shell permission levels. `safe` runs every command in an operating-system sandbox that writes only the workspace
 * and `/tmp`; `full` runs them with the user's own access. A server also takes `auto`, the old name of `full`, and
 * answers with `full`.
 */
export type Permission = "deny" | "ask" | "safe" | "full";

/** How a run answers the shell commands the model asks to run. */
export type ApprovalMode = "deny" | "auto" | "commands" | "ask";

/** Whether a question the model asks waits for the client. */
export type QuestionMode = "ask" | "decline";

/** What a message asks a busy recipient to do: steer the request it is running (the default), or wait for it to end. */
export type SendMode = "steer" | "followup";

/** What a recipient will do with a message: start a turn, steer the running one, queue it, or deliver it to a chat. */
export type Disposition = "started" | "steered" | "queued" | "delivered";

export interface ApprovalPolicy {
  /** `deny` refuses everything, `auto` approves everything, `commands` approves the named ones, `ask` asks you. */
  mode?: ApprovalMode;
  /** The commands `commands` approves, such as `"git status"` or `"pytest"`. */
  commands?: string[];
}

/** An image sent with a prompt, base64 encoded. */
export interface ImageInput {
  data: string;
  mediaType: string;
}

export interface Usage {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  reasoning_tokens: number;
  /** Time from the first token of each call to its end, summed: the window the output rate divides by. */
  seconds: number;
  requests: number;
  context_tokens: number;
  /** Whether the counted calls reported how much input they read from the cache; false means unknown, not zero.
   *  Absent from a server older than the field, which is treated as reported. */
  cache_reported?: boolean;
}

export interface ModelInfo {
  name: string;
  model: string;
  context_window: number;
  multimodal: boolean;
  efforts: string[];
  active: boolean;
  /** Share of the window, in percent, at which a request is summarized first. */
  compact_percent: number;
  /** Whether the provider searches the web for this model. */
  web_search: boolean;
  /** The tool type that search is sent as; `null` takes the default for the API the model speaks. */
  web_search_name: string | null;
  /** The name the picker shows, when the entry has one. */
  display_model?: string | null;
  /** The address requests go to; `null` takes the API's own. The token is never sent. */
  base_url?: string | null;
  /** The protocol the entry speaks. */
  api?: "chat" | "responses" | "anthropic";
  /** The sampling temperature the entry sends; `null` for the provider's own. */
  temperature?: number | null;
  /** Whether the endpoint serves hosted web search at all. */
  can_search?: boolean;
  /** The tool type search is sent as: the entry's own, or the default for the API it speaks. */
  search_name?: string;
  /** The plugin host that offered this model; `null` for an entry in the configuration file. */
  provider?: string | null;
  /** The environment variable the provider named for a token that was not set; the model cannot run until it is. */
  token_env?: string | null;
}

/** One model to add to the configuration file; the keys are the file's own. */
export interface ModelInput {
  model: string;
  token?: string;
  display_model?: string;
  base_url?: string;
  anthropic?: boolean;
  responses_api?: boolean;
  /** Say that the endpoint speaks chat completions (the default); not combinable with `anthropic` or `responses_api`. */
  chat?: boolean;
  multimodal?: boolean;
  /** Sampling temperature, from 0 to 2 (to 1 for an Anthropic model). Left out, the provider's own default is used. */
  temperature?: number;
  /**
   * Let the provider search the web for the model. DeepSeek is searched only over its Anthropic-compatible endpoint
   * (`anthropic: true`); on its chat endpoint the server refuses it.
   */
  web_search?: boolean;
  /** The exact tool type the endpoint expects for that search; left out, the default for the API is sent. */
  web_search_name?: string;
  context_window?: number;
  compact_percent?: number;
  reasoning_efforts?: string[];
}

/**
 * Changes to one configured model; a key left out stays as it is, the token included. A key sent as `null` is
 * removed from the entry (everything but the model id and the token can be): `temperature: null` goes back to the
 * provider's own, and `anthropic: null` takes the flag out of the file rather than leaving `anthropic = false`.
 */
export type ModelUpdate = Partial<Pick<ModelInput, "model" | "token">> & {
  [K in Exclude<keyof ModelInput, "model" | "token">]?: ModelInput[K] | null;
};

export interface Settings {
  model: ModelInfo;
  effort: string;
  efforts: string[];
  permission: Permission;
  permissions: string[];
  /** Whether the just-in-time harness is on: the model may write small Python tools of its own and run them. */
  harness: boolean;
  /** Why a compaction point set by `updateSettings` was not written to the configuration file; it then holds for this run only. */
  unsaved?: string | null;
}

export interface SettingsUpdate {
  model?: string;
  effort?: string;
  permission?: Permission | "auto";
  /** Turn the just-in-time harness on or off for the prompts that follow. It starts off. */
  harness?: boolean;
  /** Move the active model's compaction point; more than 0 and at most 100. Refused while a run is in progress. */
  compact_percent?: number;
}

export interface Health {
  status: "ok";
  version: string;
  workspace: string;
  /** Whether a model is configured, so a prompt can run; a fresh machine is false until `addModel`. */
  ready: boolean;
  session: string | null;
  models: number;
  busy: boolean;
}

export interface SessionInfo {
  id: string;
  title: string | null;
  created_at: string | null;
  updated_at: string | null;
  current: boolean;
  /** Whether a run is going in this session now, including one the reader is not looking at. */
  running?: boolean;
}

export interface CurrentSession {
  id: string;
  title: string | null;
  locked: boolean;
  usage: Usage;
}

export interface ToolRecord {
  call_id: string;
  name: string;
  arguments: Record<string, unknown>;
  output: string;
  ok: boolean;
  skipped: boolean;
}

export interface Message {
  /** `user`, `assistant` or `tool`; `summary` is what a compaction left in place of the older messages. */
  role: string;
  text: string;
  tool_calls: ToolRecord[];
  tool_call_id: string | null;
  tool_name: string | null;
  ok: boolean;
  images: number;
  /** A user message's images, base64 encoded, so a reopened session can show them again. */
  pictures?: { data: string; media_type: string }[];
  /** What the model call that wrote an assistant message spent, when the store recorded it. */
  usage?: Usage | null;
  /** How long the message took to produce; zero for a message typed by a person. */
  seconds?: number;
}

export interface Compaction {
  applied: boolean;
  summary: string;
  compressed: number;
  kept: number;
}

export interface ContextShare {
  name: string;
  tokens: number;
  items: number;
}

export interface ContextReport {
  window: number;
  used: number;
  measured_by: string;
  shares: ContextShare[];
  partial: boolean;
  from_provider: boolean;
}

export interface RunResult {
  text: string;
  session_id: string;
  usage: Usage;
  tools: ToolRecord[];
  stop: string | null;
  stop_message: string | null;
  questions: string[];
}

/** One plugin as a list of them shows it. */
export interface PluginEntry {
  name: string;
  /** The entry-point name it is published under, and the name a switch is written with. */
  origin: string;
  /** The program cannot run without it, so there is no switch. */
  required: boolean;
  /** Whether the next start does its work: a switch is a promise about that start, not this process. */
  enabled: boolean;
  /** Why it could not load in this process, or empty when it did. */
  failure: string;
  /**
   * The configuration key that decides the plugin (`skills.enabled`), or empty for one that `[plugins] disable`
   * holds.
   */
  setting: string;
  /** Whether there is a switch to draw; a list shows the rest without one and says `why`. */
  switchable: boolean;
  /** Why it cannot be switched, when it cannot; empty otherwise. */
  why: string;
  /** What else a list should say — a plugin that lost its name to one loaded before it, with no switch and no failure. */
  note: string;
  /**
   * What the plugin adds, in one line: its own, or the summary its distribution declares. Empty when it says neither.
   * Optional because the field is young: a server older than it hands over rows without one, and a panel that draws
   * it has to take an absent line for "says nothing" rather than printing `undefined`.
   */
  description?: string;
}

/** Where one trigger a plugin registered is. */
export interface TriggerInfo {
  /** The trigger's name. */
  name: string;
  /** `"process"` (one per process) or `"machine"` (one on the whole machine). */
  scope: string;
  /**
   * `pending`, `standby` (another process holds the machine's lock), `running`, `skipped` (another runtime in this
   * process runs it), `finished`, `failed` or `stopped`.
   */
  state: string;
  /** Why, for `standby`, `skipped` and `failed`; empty otherwise. */
  detail: string;
}

export interface PluginReport {
  loaded: string[];
  failures: string[];
  /** Every plugin a switch can reach, in the order a panel shows them. */
  entries: PluginEntry[];
  /** Every trigger the loaded plugins registered, and where each one is now. */
  triggers: TriggerInfo[];
}

/** One command every front end may run: a name, a summary, and how the run is framed. */
export interface CommandInfo {
  name: string;
  summary: string;
  when_busy: string;
  subcommands: string[];
  /** The words that cannot be run alone; a menu that picks one fills it in and waits for the rest. */
  needs_more?: string[];
}

/** What a command answered with: words, a document, or a prompt to send next. */
export interface CommandAnswer {
  message: string;
  notification: string;
  /** The text to send as a prompt when the command is a preset for a turn; empty otherwise. */
  prompt: string;
  /** What the conversation should show for that turn, which is the command as typed. */
  shown: string;
  /**
   * A Markdown document to show in a view of its own; empty when the command gave none. Optional because a server
   * older than the field sends no such key at all, and a host newer than it must read that as "no document" rather
   * than as an empty one.
   */
  markdown?: string;
  /** The cache mode the command's preset should run with; absent or empty means no preference. */
  cache?: string;
}

/** One `@` resource a prompt can carry. */
export interface MentionInfo {
  token: string;
  kind: string;
  name: string;
  description: string;
}

/** A message another session sent, waiting for this chat to answer it. */
export interface WaitingMessage {
  id: string;
  sender_id: string;
  sender: string;
  text: string;
  via: string;
  hops: number;
  /** Present when the server scoped the message listing to a session slot (single-slot or cross-slot query). */
  session_id?: string;
  /** Group chat name when the message was sent to a group rather than a direct session. */
  group?: string;
}

/** Token counters added up over some replies, as the usage ledger records them. */
export interface Totals {
  requests: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  cache_share: number | null;
  cache_reported?: boolean;
  cache_write_tokens?: number;
  duration_ns?: number;
  reasoning_duration_ns?: number;
  timed_output_tokens?: number;
  timed_duration_ns?: number;
  ttft_ns_sum?: number;
  ttft_count?: number;
}

export interface SessionTotals {
  id: string;
  title: string | null;
  started: string;
  updated: string;
  tokens: Totals;
  models: string[];
  entries: number;
  workspace?: string | null;
  days?: DayTotals[];
}

export interface ModelTotals {
  model: string;
  tokens: Totals;
}

export interface DayWorkspaceTotals {
  workspace: string;
  tokens: Totals;
}

export interface DayHourTotals {
  hour: number;
  tokens: number;
}

export interface DayTotals {
  day: string;
  tokens: Totals;
  models?: ModelTotals[];
  workspaces?: DayWorkspaceTotals[];
  hours?: DayHourTotals[];
}

/** One workspace's row in the global usage ledger. */
export interface WorkspaceTotals {
  workspace: string;
  sessions: number;
  started: string | null;
  updated: string | null;
  tokens: Totals;
  models: string[];
  model_totals?: ModelTotals[];
  days?: DayTotals[];
}

/** What the workspace's stored sessions have spent, as the terminal's `/usage` page shows it. */
export interface WorkspaceUsage {
  sessions: SessionTotals[];
  models: ModelTotals[];
  days: DayTotals[];
  total: Totals;
}

/** What every owned workspace under the store root has spent, as the terminal's `/usage` page shows it. */
export interface GlobalUsage {
  workspaces: WorkspaceTotals[];
  sessions: SessionTotals[];
  models: ModelTotals[];
  days: DayTotals[];
  total: Totals;
}

/** The totals one row of the terminal's `/resume` panel shows. */
export interface SessionStatsInfo {
  id: string;
  entries: number;
  requests: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  cache_share: number | null;
  timed_output_tokens?: number;
  timed_duration_ns?: number;
  tokens_per_second?: number | null;
}

/** Whether the model may compact this session itself, and the session's own choice. */
export interface SelfCompaction {
  choice: boolean | null;
  effective: boolean;
}

/** One model asked one short question by `client.checkModels()`. */
export interface ModelCheck {
  model: string;
  model_id: string;
  ok: boolean;
  seconds: number;
  detail: string;
  input_tokens: number | null;
  output_tokens: number | null;
}

export interface RunState {
  running: boolean;
  pending: PendingRequest | null;
}

export interface PendingRequest {
  kind: "approval" | "question";
  call_id: string;
  command?: string | null;
  work_dir?: string | null;
  timeout_seconds?: number | null;
  remember_supported?: boolean;
  question?: string | null;
  options?: string[];
  allow_multiple?: boolean;
}

export interface ResumeInfo {
  resumable: boolean;
  kind: string | null;
  description: string | null;
}

/** Every event a run streams, discriminated by `type`. */
export type RunEvent =
  | { type: "text_delta"; text: string }
  | { type: "reasoning_delta"; text: string }
  | { type: "reasoning_started" }
  | { type: "reasoning_finished" }
  | { type: "tool_started"; call_id: string; name: string; arguments: Record<string, unknown> }
  | { type: "subagent_activity"; call_id: string; activity: string }
  | { type: "tool_progress"; call_id: string; output: string }
  | { type: "tool_finished"; call_id: string; name: string; output: string; ok: boolean; skipped: boolean }
  | { type: "server_tool_started"; call_id: string; name: string; arguments: Record<string, unknown> }
  | {
      type: "server_tool_finished";
      call_id: string;
      name: string;
      arguments: Record<string, unknown>;
      output: string;
      ok: boolean;
    }
  | { type: "approval_requested"; call_id: string; command: string; work_dir?: string | null; approved: boolean | null }
  | {
      type: "question_asked";
      call_id: string;
      question: string;
      options: string[];
      allow_multiple: boolean;
      answered: boolean;
    }
  | { type: "usage_updated"; usage: Usage }
  | { type: "compaction_started" }
  | { type: "compaction_delta"; text: string }
  | { type: "compaction_finished"; applied: boolean; summary: string }
  | { type: "model_stopped"; reason: string; message: string | null }
  | { type: "steered"; text: string }
  | { type: "steering_finished" }
  | { type: "steering_interrupted"; text: string }
  | { type: "notice"; text: string; level?: "info" | "warn" }
  | { type: "finished"; text: string }
  | { type: "event"; name: string };

/** One frame of the event stream: its SSE name and its parsed payload. */
export interface StreamFrame {
  event: "event" | "result" | "error" | "cancelled";
  data: RunEvent | RunResult | { error: string; message: string } | { type: "cancelled" } | string;
}

/** Options every run takes, whether it starts a prompt or continues one. */
export interface RunOptions {
  approvals?: ApprovalPolicy;
  questions?: QuestionMode;
  /** Seconds the whole run may take. */
  timeout?: number;
  /** Seconds an `ask` approval waits for you before the safe default. A question waits until you answer it. */
  answerTimeout?: number;
  keepEvents?: boolean;
  /** Called with every frame before it is queued, for logging. */
  onEvent?: (frame: StreamFrame) => void;
  /** Answers an approval the run is suspended on; omit it and the server's `answerTimeout` decides. */
  onApproval?: (request: { call_id: string; command: string; timeout_seconds?: number | null }) => boolean | Promise<boolean>;
  /** Answers a question; returning `null` declines it. */
  onQuestion?: (request: {
    call_id: string;
    question: string;
    options: string[];
    allow_multiple: boolean;
  }) => string | null | Promise<string | null>;
  /** Aborts the request; the server stops the run when the connection closes. */
  signal?: AbortSignal;
}

/**
 * How one request may use the provider's prompt cache. `read_write` extends the cached prefix, `read` reuses a warm
 * one without marking this request's own content, and `off` sends no cache directive at all.
 */
export type CacheMode = "off" | "read" | "read_write";

export interface PromptOptions extends RunOptions {
  /** Pictures for a model that takes them; `data` is base64. */
  images?: ImageInput[];
  /** Resolve `@path` mentions, as the terminal does. Defaults to true on the server. */
  mentions?: boolean;
  /** Text the model reads after the prompt and the conversation does not show — a command's preset. */
  instructions?: string;
  /** How far this request may use the provider's prompt cache; omitted is the server's default (`read_write`). */
  cache?: CacheMode;
}

/** The token counts of a session or a run. */
export function totalTokens(usage: Usage): number {
  return usage.input_tokens + usage.output_tokens;
}

/** One repository of a library harness: what its manifest says and the files in it. */
export interface HarnessRepository {
  name: string;
  version: string;
  description: string;
  tools: string[];
  /** Every file, by relative path; a link is listed, never followed. Empty in `entries()`, which has `file_count`. */
  files: string[];
  /** Why the manifest could not be read, or empty. */
  error: string;
  /** How many files there are, whether or not `files` is filled. */
  file_count: number;
}

/** One harness of the user-level library. `state`: `ok`, `changed`, `missing` or `damaged`. */
export interface HarnessEntry {
  name: string;
  /** `owner/repo@ref`, `fork of x` or `local`. */
  origin: string;
  commit: string;
  /** Empty in `entries()`, whose list is cheap; `entry(name)` says it. */
  state: "" | "ok" | "changed" | "missing" | "damaged";
  /** Whether `[harness] use` names it. */
  in_use: boolean;
  repositories: HarnessRepository[];
}

/**
 * A download inspected and not yet kept. Nothing in it was imported. `add` / `update` take `commit` and `digest` back
 * and keep it only when the download is still what was shown.
 */
export interface HarnessPreview {
  action: "add" | "update";
  name: string;
  source: string;
  commit: string;
  digest: string;
  version: string;
  description: string;
  tools: string[];
  banned: string[];
  files: string[];
  size: number;
  /** For an update, what would change, one line each. */
  changes: string[];
  up_to_date: boolean;
  /** Shown beside the preview: the code runs on this machine. */
  caution: string;
  /** Each symbolic link in `files` and where it points: how code can reach a file outside the harness. */
  links: Record<string, string>;
}
