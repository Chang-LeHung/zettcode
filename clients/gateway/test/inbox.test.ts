import assert from "node:assert/strict";
import { test } from "node:test";
import { selectInbox, type InboxFilter } from "../src/lib/inbox";
import type { GraphGroup, GraphMessage, Thread } from "../src/types";

function role(id: string, updated_at: number, overrides: Partial<Thread> = {}): Thread {
  return {
    id, updated_at, kind: "daemon", name: id, handle: id, title: "", workspace: "/w", status: "idle", online: true,
    model: null, effort: null, permission: null, pid: 1, started_at: 1, preview: "", unread: 0, direct: true, locked: false,
    ...overrides,
  };
}

function group(name: string, created: number, ts?: number): GraphGroup {
  const last: GraphMessage | undefined = ts === undefined ? undefined : {
    id: 1, ts, from: { session_id: "a", handle: "a", title: "" }, to: { kind: "group", name }, recipients: [],
    text: "Release checklist", via: "agent", hops: 1, mode: "followup", status: "delivered", disposition: "queued",
  };
  return { name, created, last, members: [] };
}

const keys = (entries: { key: string }[]) => entries.map((entry) => entry.key);
const unread = (name: string) => name === "team" ? 2 : 0;
const members = (entry: GraphGroup) => entry.name === "team" ? ["Reviewer"] : [];

test("roles and groups share activity order independent of presence, with a stable tie break", () => {
  const threads = [role("z", 20), role("a", 20, { online: false }), role("stopped", 40, { online: false })];
  const groups = [group("new", 25), group("team", 5, 35)];
  const { recent } = selectInbox(threads, groups, "All", "", unread, members);
  assert.deepEqual(keys(recent), ["role:stopped", "group:team", "group:new", "role:a", "role:z"]);
  assert.deepEqual(threads.map((thread) => thread.id), ["z", "a", "stopped"]);
});

test("pinned and archived roles keep separate sections, ordered by activity", () => {
  const threads = [
    role("old-pin", 10, { pinned: true }), role("new-pin", 20, { pinned: true, online: false }),
    role("old-archive", 30, { archived: true }), role("new-archive", 40, { archived: true, pinned: true }),
    role("recent", 50),
  ];
  const inbox = selectInbox(threads, [], "All", "", unread, members);
  assert.deepEqual(keys(inbox.pinned), ["role:new-pin", "role:old-pin"]);
  assert.deepEqual(keys(inbox.recent), ["role:recent"]);
  assert.deepEqual(keys(inbox.archived), ["role:new-archive", "role:old-archive"]);
});

test("filters keep unread rows of either kind, and search still matches previews, members and archived roles", () => {
  const threads = [
    role("reader", 20, { unread: 1, preview: "Release tasks" }), role("read", 25, { pinned: true }),
    role("put-away", 50, { unread: 1, archived: true, pinned: true, preview: "Release notes" }),
  ];
  const groups = [group("quiet", 10), group("team", 5, 30)];
  const pick = (filter: InboxFilter, query = "") => selectInbox(threads, groups, filter, query, unread, members);
  assert.deepEqual(keys(pick("Unread").recent), ["group:team", "role:reader"]);
  assert.deepEqual(pick("Unread").pinned, []);
  assert.deepEqual(pick("Unread").archived, []);
  assert.deepEqual(keys(pick("Groups").recent), ["group:team", "group:quiet"]);
  assert.deepEqual(pick("Groups").pinned, []);
  assert.deepEqual(pick("Groups").archived, []);
  assert.deepEqual(keys(pick("All", " RELEASE ").recent), ["role:put-away", "group:team", "role:reader"]);
  assert.deepEqual(pick("All", "release").archived, []);
  assert.deepEqual(keys(pick("Groups", "reviewer").recent), ["group:team"]);
  assert.deepEqual(pick("Unread", "put-away").recent, []);
});
