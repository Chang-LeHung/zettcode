// The gateway's endpoints, typed. A view calls these and never builds a URL.

import type {
  DirectoryListing,
  GatewayConfig,
  HarnessModel,
  ModelOption,
  GraphData,
  Usage,
  OlderMessages,
  Picture,
  GatewayStatus,
  SendReply,
  SpawnReply,
  SpawnRequest,
  Thread,
  Timeline,
  ThreadDetail,
  VendorBotForm,
} from "../types";
import { request } from "./http";

const id = (value: string): string => encodeURIComponent(value);

export const gateway = {
  session: () => request<{ authenticated: boolean; open: boolean; role?: "read" | "write" | null }>("GET", "/api/session"),
  login: (token: string) => request<{ authenticated: boolean; role?: "read" | "write" }>("POST", "/api/login", { token }),
  logout: () => request<{ authenticated: boolean }>("POST", "/api/logout"),
  threads: () => request<{ threads: Thread[]; status: GatewayStatus }>("GET", "/api/threads"),
  thread: (threadId: string, all = false) =>
    request<ThreadDetail>("GET", `/api/threads/${id(threadId)}${all ? "?all=1" : ""}`),
  recheck: (threadId: string) => request<{ thread: Thread }>("POST", `/api/threads/${id(threadId)}/recheck`),
  read: (threadId: string) => request<{ ok: true }>("POST", `/api/threads/${id(threadId)}/read`),
  updateProfile: (threadId: string, changes: { name?: string; avatar?: string; pinned?: boolean; archived?: boolean }) =>
    request<{ thread: Thread }>("PATCH", `/api/threads/${id(threadId)}/profile`, changes),
  send: (threadId: string, text: string, reply: boolean, pictures: Picture[] = []) =>
    request<SendReply>("POST", `/api/threads/${id(threadId)}/send`, {
      text,
      reply,
      ...(pictures.length ? { images: pictures.map(({ media_type, data }) => ({ media_type, data })) } : {}),
    }),
  spawn: (form: SpawnRequest) => request<SpawnReply>("POST", "/api/daemons", form),
  harnessModels: (harnessId: string, workspace: string) =>
    request<{ models: HarnessModel[]; fallback: boolean }>(
      "GET",
      `/api/harnesses/${encodeURIComponent(harnessId)}/models?workspace=${encodeURIComponent(workspace)}`,
    ),
  vendorModels: (provider: VendorBotForm["provider"]) =>
    request<{ models: { id: string; label: string }[] }>("GET", `/api/bots/vendor/models/${id(provider)}`),
  createVendorBot: (form: VendorBotForm) => request<{ bot: { id: string } }>("POST", "/api/bots/vendor", form),
  stopVendorBot: (threadId: string) => request("POST", `/api/bots/vendor/${id(threadId)}/stop`, {}),
  restartVendorBot: (threadId: string) => request("POST", `/api/bots/vendor/${id(threadId)}/restart`, {}),
  removeVendorBot: (threadId: string) => request<{ deleted: boolean }>("DELETE", `/api/bots/vendor/${id(threadId)}`),
  stop: (threadId: string, force = false) =>
    request<{ result: string }>("POST", `/api/daemons/${id(threadId)}/stop`, { force }),
  /** Start a stopped daemon again as it was, on its own conversation. `note` says when it could not keep something (a removed model). */
  restart: (threadId: string) =>
    request<{ thread: Thread | null; note?: string }>("POST", `/api/daemons/${id(threadId)}/restart`, {}),
  remove: (threadId: string) =>
    request<{ deleted: boolean; result: string; warning?: string }>("DELETE", `/api/daemons/${id(threadId)}`),
  log: (threadId: string) => request<{ text: string }>("GET", `/api/daemons/${id(threadId)}/log`),
  config: () => request<GatewayConfig>("GET", "/api/config"),
  addModel: (entry: Record<string, unknown>) =>
    request<{ models: ModelOption[] }>("POST", "/api/models", entry),
  changeModel: (name: string, changes: Record<string, unknown>) =>
    request<{ models: ModelOption[] }>("PATCH", `/api/models/${encodeURIComponent(name)}`, changes),
  removeModel: (name: string) => request<{ models: ModelOption[] }>("DELETE", `/api/models/${encodeURIComponent(name)}`),
  graph: () => request<GraphData>("GET", "/api/graph"),
  usage: () => request<Usage>("GET", "/api/usage"),
  older: (before: number, limit = 50, group = "") =>
    request<OlderMessages>(
      "GET",
      `/api/graph/older?before=${before}&limit=${limit}${group ? `&group=${encodeURIComponent(group)}` : ""}`,
    ),
  sendGroup: (name: string, text: string) =>
    request<{ delivered: { to: string; disposition: string }[] }>("POST", `/api/groups/${id(name)}/send`, { text }),
  joinGroup: (name: string) => request<{ group: string }>("POST", `/api/groups/${id(name)}/join`, {}),
  inviteGroupMember: (name: string, member: string) =>
    request<{ group: string; member: string }>("POST", `/api/groups/${id(name)}/members`, { member }),
  createGroup: (name: string, members: string[]) =>
    request<{ group: string; members: string[] }>("POST", "/api/groups", { name, members }),
  deleteGroup: (name: string) => request<{ group: string }>("DELETE", `/api/groups/${id(name)}`),
  leaveGroup: (name: string) => request<{ group: string; member: string }>("POST", `/api/groups/${id(name)}/leave`, {}),
  removeGroupMember: (name: string, member: string) =>
    request<{ group: string; member: string }>("DELETE", `/api/groups/${id(name)}/members/${id(member)}`),
  timeline: (since: number, until: number, limit = 20000) =>
    request<Timeline>("GET", `/api/graph/timeline?since=${since}&until=${until}&limit=${limit}`),
  directories: (path: string) => request<DirectoryListing>("GET", `/api/dirs?path=${encodeURIComponent(path)}`),
};
