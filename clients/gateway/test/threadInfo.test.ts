import assert from "node:assert/strict";
import { test, type TestContext } from "node:test";
import "./dom-setup";
import { createApp } from "vue";
import ThreadInfo from "../src/components/chat/ThreadInfo.vue";
import { settings } from "../src/stores/config";
import type { GatewayConfig, HarnessInfo, Thread } from "../src/types";

const codex: HarnessInfo = {
  id: "codex",
  title: "Codex",
  permissions: ["read-only", "workspace-write"],
  default_permission: "workspace-write",
  models: [{ id: "gpt-5", label: "GPT-5" }],
  collaboration_modes: ["default", "plan"],
};

function thread(patch: Partial<Thread> = {}): Thread {
  return {
    id: "bot",
    kind: "daemon",
    name: "Reviewer",
    handle: "reviewer",
    title: "",
    workspace: "/work/project",
    status: "idle",
    online: true,
    model: "gpt-5",
    effort: null,
    permission: "safe",
    pid: 0,
    started_at: 0,
    updated_at: 0,
    preview: "",
    unread: 0,
    direct: true,
    locked: false,
    ...patch,
  };
}

function mount(t: TestContext, value: Thread): HTMLElement {
  Object.assign(globalThis, { Element: window.Element, SVGElement: window.SVGElement });
  const previous = settings.data;
  settings.data = {
    version: "",
    roots: [],
    permissions: ["deny", "ask", "safe", "full"],
    models: [],
    allow_full: true,
    harnesses: [codex],
  } satisfies GatewayConfig;
  const host = document.createElement("div");
  const app = createApp(ThreadInfo, { thread: value });
  app.mount(host);
  t.after(() => {
    app.unmount();
    settings.data = previous;
  });
  return host;
}

function rows(host: HTMLElement): Record<string, string> {
  return Object.fromEntries(
    Array.from(host.querySelectorAll(".kv")).map((row) => {
      const [label, value] = Array.from(row.children);
      return [label?.textContent?.trim() ?? "", value?.textContent?.trim() ?? ""];
    }),
  );
}

test("a harness daemon shows its harness title and its own permission mode", (t) => {
  const found = rows(mount(t, thread({ harness: "codex", permission: "workspace-write" })));
  assert.equal(found.Harness, "Codex");
  assert.equal(found.Permission, "Workspace write");
  assert.equal("Shell level" in found, false);
});

test("a native daemon is not shown with ZettCode as an external harness and keeps its shell level", (t) => {
  const found = rows(mount(t, thread({ harness: "zettcode", permission: "safe" })));
  assert.equal("Harness" in found, false);
  assert.equal(found["Shell level"], "safe");
  assert.equal("Permission" in found, false);
});
