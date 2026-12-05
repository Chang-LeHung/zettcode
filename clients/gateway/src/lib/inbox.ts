import type { GraphGroup, Thread } from "../types";

export const INBOX_FILTERS = ["All", "Unread", "Groups"] as const;
export type InboxFilter = (typeof INBOX_FILTERS)[number];

type RoleEntry = { kind: "role"; key: string; activity: number; thread: Thread };
type InboxEntry = RoleEntry | { kind: "group"; key: string; activity: number; group: GraphGroup };

/** Search can find an archived role; otherwise archived roles are set aside in All. Only active roles can be pinned. */
export function selectInbox(
  threads: readonly Thread[],
  groups: readonly GraphGroup[],
  filter: InboxFilter,
  query: string,
  groupUnread: (name: string) => number,
  memberNames: (group: GraphGroup) => readonly string[],
) {
  const needle = query.trim().toLowerCase();
  const matches = (field: string): boolean => field.toLowerCase().includes(needle);
  const pinned: RoleEntry[] = [];
  const recent: InboxEntry[] = [];
  const archived: RoleEntry[] = [];

  if (filter !== "Groups") {
    for (const thread of threads) {
      if (filter === "Unread" && (!thread.unread || thread.archived)) continue;
      if (needle && ![thread.name, thread.title, thread.workspace, thread.id, thread.handle, thread.preview].some(matches)) continue;
      const entry: InboxEntry = { kind: "role", key: `role:${thread.id}`, activity: thread.updated_at, thread };
      if (thread.archived && !needle) archived.push(entry);
      else if (thread.pinned && !thread.archived) pinned.push(entry);
      else recent.push(entry);
    }
  }
  for (const group of groups) {
    if (filter === "Unread" && !groupUnread(group.name)) continue;
    if (needle && !matches(group.name) && !matches(group.last?.text ?? "") && !memberNames(group).some(matches)) continue;
    recent.push({ kind: "group", key: `group:${group.name}`, activity: group.last?.ts ?? group.created, group });
  }

  // On equal timestamps, do not inherit the server's online-first order.
  const latest = (a: InboxEntry, b: InboxEntry): number => b.activity - a.activity || a.key.localeCompare(b.key);
  return { pinned: pinned.sort(latest), recent: recent.sort(latest), archived: archived.sort(latest) };
}
