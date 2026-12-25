// The shapes the gateway's JSON uses. They mirror zettcode/src/zettcode/gateway/service.py and chat.py; a field that is
// added there is added here, and nothing else on the page reads a response any other way.

export type Kind = "daemon" | "session" | "external";

/** What a thread is doing. `offline` is a daemon the broker does not list yet; `dead` is one whose process is gone. */
export type Status = "idle" | "working" | "starting" | "stopping" | "offline" | "dead";

export type VendorProvider = "codex" | "claude" | "gemini";
export interface VendorBotForm {
  provider: VendorProvider;
  name: string;
  workspace: string;
  permission: "read" | "workspace" | "full";
  model?: string;
  system_prompt?: string;
}

export interface HarnessModel {
  id: string;
  label: string;
}

/** An external harness the gateway can spawn daemons for. Its permissions are the harness's own modes, not shell levels. */
export interface HarnessInfo {
  id: string;
  title: string;
  permissions: string[];
  /** The mode a new daemon starts in, or null when this platform cannot host the harness's daemons. */
  default_permission: string | null;
  /** Static fallback catalog, used when discovery is unavailable or returns nothing. */
  models: HarnessModel[];
  collaboration_modes: string[];
}

/** A daemon started through an external harness. `effort` belongs to ZettCode's native roles only. */
export interface HarnessBotForm {
  workspace: string;
  name: string;
  permission: string;
  harness: string;
  model?: string;
  system_prompt?: string;
}

/** What `POST /api/daemons` accepts: ZettCode's own role fields, or an external harness daemon. */
export type SpawnRequest = Partial<SpawnForm> & { harness?: string };

export interface Thread {
  provider?: VendorProvider;
  /** The external harness a daemon thread runs on; absent, null, or "zettcode" for ZettCode and vendor bots. */
  harness?: string | null;
  /** This owned bot's provider supports group chat. It must also be online to be added. */
  group_eligible?: boolean;
  id: string;
  kind: Kind;
  name: string;
  handle: string;
  title: string;
  workspace: string;
  status: Status;
  online: boolean;
  model: string | null;
  effort: string | null;
  permission: string | null;
  pid: number;
  started_at: number;
  updated_at: number;
  preview: string;
  unread: number;
  /** The session runs a message as its own prompt and answers by itself. */
  direct: boolean;
  /** An unreachable session that another process has open. */
  locked: boolean;
  /** A page-set picture data URL, or empty for the generated avatar. */
  avatar?: string;
  /** The plugin type a gateway-started external agent came from, when it has one. */
  agent?: string;
  /** Kept at the top of the list, and archived: out of it until searched for or asked for. Set at the gateway, so every browser sees them. */
  pinned?: boolean;
  archived?: boolean;
}

export type ChatItem =
  | { kind: "out" | "in" | "reply" | "user" | "note"; text: string; images?: ChatImage[] }
  | { kind: "from"; text: string; sender: string; via: string; images?: ChatImage[] }
  | { kind: "tool"; name: string; brief: string; ok?: boolean; output?: string };

export interface Limits {
  max_text: number;
  rate_limit: number;
  rate_window: number;
  /** What a message may carry in pictures; older gateways do not say, and the page then uses the broker's defaults. */
  max_images?: number;
  max_image_bytes?: number;
  max_images_bytes?: number;
  used: number;
}

/** A picture in a conversation: fetched by its id, or shown from `src` while it is still only on this page. */
export interface ChatImage {
  id: string;
  media_type: string;
  bytes: number;
  src?: string;
}

/** A picture picked on this page, ready to send: the file in base64, and a small preview to draw. */
export interface Picture {
  media_type: string;
  data: string;
  src: string;
  bytes: number;
  name: string;
}

export interface GatewayStatus {
  version: string;
  gateway: { id: string; handle: string };
  /** The page is an external session: no pictures or direct prompts. */
  external?: boolean;
  broker: { reachable: boolean };
  limits: Limits;
}

export interface ThreadDetail {
  thread: Thread;
  items: ChatItem[];
  total: number;
  truncated: boolean;
  /** Where the unread stretch begins, as an index into `items`, or null when nothing is unread: a chat opened on it
      scrolls there, as a messenger does. */
  unread_from?: number | null;
  /** What the turn running now has said so far, or null when none is running. */
  live: LiveTurn | null;
}

export interface LiveTool {
  id: string;
  name: string;
  brief: string;
  ok: boolean | null;
}

/** A turn as it happens: the answer so far, whether the model is reasoning, and the tools it has called. */
export interface LiveTurn {
  /** The number the gateway gave the turn, which its pieces and its end carry; absent from an older gateway. */
  turn?: number;
  text: string;
  thinking: boolean;
  tools: LiveTool[];
}

/** One piece of a turn, as the socket delivers it; `turn` says which turn it belongs to (absent from an older gateway). */
export type StreamPiece = { turn?: number } & (
  | { kind: "begin" | "thinking" | "end" }
  | { kind: "text"; text: string }
  | { kind: "tool"; id: string; name: string; brief: string }
  | { kind: "tool_end"; id: string; ok: boolean }
);

export interface ModelOption {
  name: string;
  model: string;
  default: boolean;
  context_window: number;
  multimodal: boolean;
  efforts: string[];
  api: string;
  display_model?: string | null;
  compact_percent?: number;
  base_url?: string | null;
  temperature?: number | null;
  web_search?: boolean;
  web_search_name?: string | null;
  can_search?: boolean;
}

/** What a model form edits: every field as the person sees it, text where the file holds a number. */
export interface ModelDraft {
  model: string;
  display_model: string;
  api: "chat" | "responses" | "anthropic";
  base_url: string;
  token: string;
  context_window: string;
  compact_percent: string;
  temperature: string;
  multimodal: boolean;
  web_search: boolean;
  efforts: string[];
}

export interface GatewayConfig {
  version: string;
  roots: string[];
  allow_full: boolean;
  harnesses?: HarnessInfo[];
  vendor_providers?: VendorProvider[];
  permissions: string[];
  models: ModelOption[];
}

export interface SpawnForm {
  workspace: string;
  model: string;
  effort: string;
  permission: string;
  name: string;
  system_prompt: string;
}

export interface SendReply {
  to: string;
  /** `string` is kept for a disposition a newer server adds; the page draws anything but `queued` as a turn. */
  disposition: "started" | "steered" | "queued" | "delivered" | string;
  direct: boolean;
  status: GatewayStatus;
}

export interface SpawnReply {
  thread: Thread | null;
  first?: { ok: boolean; disposition?: string; error?: { code: string; message: string } };
}

export interface DirectoryListing {
  path: string;
  parent: string | null;
  dirs: { name: string; path: string }[];
}

/** An event the socket delivers. */
export type GatewayEvent =
  | { type: "threads"; threads: Thread[]; status: GatewayStatus }
  | { type: "thread"; id: string }
  | { type: "stream"; id: string; event: StreamPiece }
  | { type: "inbound"; id: string; sender: string; text: string }
  | { type: "traffic"; message: GraphMessage }
  | { type: "graph" };

/** How a message got into the broker: typed by a person, sent by an agent's tool, or sent by an outside process. */
export type Via = "user" | "agent" | "external";

export interface GraphSession {
  session_id: string;
  handle: string;
  title: string;
  workspace: string;
  status: "idle" | "working";
  kind: "zettcode" | "external";
}

export interface GraphGroup {
  name: string;
  members: string[];
  /** Epoch seconds. */
  created: number;
  /** The newest message written in it, which a chat list shows under its name; absent from an older broker. */
  last?: GraphMessage | null;
}

/** The undirected total of the 1:1 messages two sessions have exchanged. */
export interface GraphEdge {
  a: string;
  b: string;
  count: number;
  last: number;
}

export interface GraphParty {
  session_id: string;
  handle: string;
  title: string;
}

export interface GraphTarget {
  kind: "session" | "group";
  session_id?: string;
  handle?: string;
  title?: string;
  name?: string;
}

export interface GraphMessage {
  id: number;
  /** Epoch seconds. */
  ts: number;
  from: GraphParty;
  to: GraphTarget;
  /** The sessions the message actually reached. */
  recipients: string[];
  text: string;
  via: Via;
  hops: number;
  mode: "steer" | "followup";
  status: "delivered" | "partial" | "held";
  disposition: string;
}

/** What `GET /api/graph` answers: the roster, the groups, the pair totals and the latest messages (oldest first). */
export interface GraphData {
  sessions: GraphSession[];
  groups: GraphGroup[];
  edges: GraphEdge[];
  recent: GraphMessage[];
}

/** Stored messages from before one the page already holds: oldest first, and whether any older ones remain. */
export interface OlderMessages {
  messages: GraphMessage[];
  more: boolean;
}

/** A window of stored traffic for replay: oldest first, `span` is the oldest and newest ts held, `now` the server clock. */
export interface Timeline {
  messages: GraphMessage[];
  /** The stretch held more than was returned: the newest are here and its start is missing. */
  truncated?: boolean;
  span: [number, number] | null;
  now: number;
}

/** A message sent from this page that the stored conversation does not show yet. */
export interface Pending {
  key: number;
  text: string;
  /** The pictures that went, or will go again, with it. */
  pictures?: Picture[];
  /** How many of this text the conversation must hold before this message counts as shown. */
  target: number;
  state: "sending" | "started" | "queued" | "failed";
  at: number;
  error?: { code: string; message: string; uncertain: boolean };
}

/** What a session or a set of them has spent. `cache_rate` is the cached share of the input (0–1), or null when not measured. */
export interface UsageTotals {
  requests: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  reasoning_tokens: number;
  cache_rate: number | null;
  /** The input of the sessions that reported their cache: what `cache_rate` is a share of (`input_tokens` counts the others too). */
  cache_input_tokens: number;
}

/** One listed session (a daemon, or a terminal session) with what it has spent and how full its context is. */
export interface UsageRow extends UsageTotals {
  id: string;
  name: string;
  kind: "daemon" | "session";
  status: Status;
  online: boolean;
  workspace: string;
  model: string | null;
  context_tokens: number | null;
  context_window: number | null;
}

/** A group: the sum of the members that were measured, and which members are not running. */
export interface UsageGroup extends UsageTotals {
  name: string;
  members: number;
  measured: number;
  /** The members that are stopped or not connected, by session id. */
  offline_ids: string[];
}

/** What `GET /api/usage` answers. */
export interface Usage {
  sessions: UsageRow[];
  groups: UsageGroup[];
  /** False when the broker could not be asked: `groups` is then empty because it is unknown, not because there are none. */
  groups_known: boolean;
  total: UsageTotals;
}
