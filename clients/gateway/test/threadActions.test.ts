import assert from "node:assert/strict";
import { test } from "node:test";
import "./dom-setup";
import { deleteDaemon } from "../src/components/chat/threadActions";
import { setLanguage } from "../src/i18n";
import { closeSheet, sheets, toasts } from "../src/stores/ui";
import type { Thread } from "../src/types";

const thread: Thread = {
  id: "role", kind: "daemon", name: "Reviewer", handle: "", title: "", workspace: "/w", status: "offline",
  online: false, model: null, effort: null, permission: null, pid: 0, started_at: 0, updated_at: 0,
  preview: "", unread: 0, direct: true, locked: false,
};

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
