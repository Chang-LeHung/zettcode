import assert from "node:assert/strict";
import { test } from "node:test";
import "./dom-setup";
import { canRestart, deleteDaemon, restartNow, stopDaemon } from "../src/components/chat/threadActions";
import { settings } from "../src/stores/config";
import { loadCreatedBot, lobby, threadOf } from "../src/stores/threads";
import { setLanguage } from "../src/i18n";
import { closeSheet, sheets, toasts } from "../src/stores/ui";
import type { Thread } from "../src/types";

const thread: Thread = {
  id: "role", kind: "daemon", name: "Reviewer", handle: "", title: "", workspace: "/w", status: "offline",
  online: false, model: null, effort: null, permission: null, pid: 0, started_at: 0, updated_at: 0,
  preview: "", unread: 0, direct: true, locked: false,
};

const vendor: Thread = { ...thread, id: "vendor", kind: "external", provider: "codex" };

test("a stopped native Ask daemon can restart under --no-full without a permission override", async (t) => {
  const previous = settings.data;
  settings.data = { version: "", roots: [], models: [], permissions: ["deny", "ask", "safe", "full"], allow_full: false };
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.after(() => { settings.data = previous; t.mock.timers.runAll(); });
  const stopped: Thread = { ...thread, status: "dead", permission: "ask" };
  assert.equal(canRestart(stopped), true);
  assert.equal(canRestart({ ...stopped, permission: "full" }), false);
  const calls: [string, string | undefined, BodyInit | null | undefined][] = [];
  t.mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    calls.push([url, init?.method, init?.body]);
    return new Response(JSON.stringify(url === "/api/threads" ? { threads: [] } : { thread: stopped }));
  });
  assert.equal(await restartNow(stopped), true);
  assert.deepEqual(calls[0], ["/api/daemons/role/restart", "POST", "{}"]);
});

test("vendor lifecycle uses only vendor routes", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.after(() => t.mock.timers.runAll());
  const calls: [string, string | undefined][] = [];
  t.mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    calls.push([url, init?.method]);
    return new Response(JSON.stringify(url === "/api/threads" ? { threads: [] } : { deleted: true }));
  });
  assert.equal(await restartNow(vendor), true);
  for (const action of [stopDaemon, deleteDaemon]) {
    const pending = action(vendor);
    const sheet = sheets.at(-1)!;
    await (sheet.props.run as () => Promise<void>)();
    closeSheet(sheet.id, true);
    await pending;
  }
  assert.deepEqual(calls.filter(([url]) => url !== "/api/threads"), [
    ["/api/bots/vendor/vendor/restart", "POST"],
    ["/api/bots/vendor/vendor/stop", "POST"],
    ["/api/bots/vendor/vendor", "DELETE"],
  ]);
  assert.equal(toasts.at(-1)?.text, "Deleted");
});

test("a saved vendor bot can open if refreshing the lobby fails", async (t) => {
  const oldThreads = lobby.threads;
  t.after(() => { lobby.threads = oldThreads; });
  lobby.threads = [thread];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url === "/api/threads") return new Response("", { status: 500 });
    assert.equal(url, "/api/threads/vendor");
    return new Response(JSON.stringify({ thread: vendor }));
  });
  await loadCreatedBot(vendor.id);
  assert.deepEqual(threadOf(vendor.id), vendor);
  assert.deepEqual(threadOf(thread.id), thread);
});

for (const deleted of [true, false]) {
  test(`delete shows ${deleted ? "localized success" : "the stale-role result"} and any warning even if refreshing fails`, async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    setLanguage("zh");
    t.after(() => {
      setLanguage("en");
      t.mock.timers.runAll();
    });
    const calls: [string, string | undefined][] = [];
    const result = deleted ? "Actual backend deletion result" : "No daemon record remains; the bot was forgotten without deleting a session";
    const warning = "Bot role is hidden, but removing it from roles.json failed.";
    t.mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      calls.push([url, init?.method]);
      if (url === "/api/threads") return new Response("", { status: 500 });
      return new Response(JSON.stringify({ deleted, result, warning }));
    });

    const deleting = deleteDaemon(thread);
    const sheet = sheets.at(-1)!;
    await (sheet.props.run as () => Promise<void>)();
    assert.equal(toasts.length, 0);
    closeSheet(sheet.id, true);
    await deleting;

    assert.deepEqual(calls, [["/api/daemons/role", "DELETE"], ["/api/threads", "GET"]]);
    assert.deepEqual(toasts.map(({ text, kind }) => ({ text, kind })), [
      { text: deleted ? "已删除" : result, kind: "" }, { text: warning, kind: "bad" },
    ]);
  });
}
