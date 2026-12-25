import assert from "node:assert/strict";
import { test, type TestContext } from "node:test";
import "./dom-setup";
import { createApp, nextTick } from "vue";
import NewForm from "../src/components/spawn/NewForm.vue";
import { settings } from "../src/stores/config";
import { draft, resetDraft, vendor } from "../src/stores/spawn";
import { lobby } from "../src/stores/threads";
import { toasts } from "../src/stores/ui";
import type { GatewayConfig, HarnessInfo, Thread } from "../src/types";

const codex: HarnessInfo = {
  id: "codex",
  title: "Codex",
  permissions: ["read-only", "workspace-write"],
  default_permission: "workspace-write",
  models: [{ id: "gpt-5", label: "GPT-5" }],
  collaboration_modes: ["default", "plan"],
};
const claude: HarnessInfo = {
  id: "claude-code",
  title: "Claude Code",
  permissions: ["deny", "auto"],
  default_permission: "auto",
  models: [],
  collaboration_modes: ["default"],
};

function config(overrides: Partial<GatewayConfig> = {}): GatewayConfig {
  return {
    version: "",
    roots: [],
    permissions: ["deny", "ask", "safe", "full"],
    models: [],
    allow_full: true,
    harnesses: [codex, claude],
    vendor_providers: ["gemini", "codex", "claude"],
    ...overrides,
  };
}

function mount(t: TestContext, data: GatewayConfig = config()): HTMLElement {
  Object.assign(globalThis, { Element: window.Element, SVGElement: window.SVGElement });
  const previous = settings.data;
  settings.data = data;
  resetDraft();
  const host = document.createElement("div");
  const app = createApp(NewForm);
  app.mount(host);
  t.after(() => {
    app.unmount();
    settings.data = previous;
    resetDraft();
  });
  return host;
}

async function pick(host: HTMLElement, backend: string): Promise<void> {
  const select = host.querySelector("#bot-provider") as HTMLSelectElement;
  select.value = backend;
  select.dispatchEvent(new window.Event("change"));
  await nextTick();
}

test("the New bot form offers harnesses first and gives a harness its own model and permission cards", async (t) => {
  const host = mount(t);
  const options = Array.from((host.querySelector("#bot-provider") as HTMLSelectElement).options);
  assert.deepEqual(options.map((option) => [option.value, option.textContent?.trim()]), [
    ["zettcode", "ZettCode"],
    ["codex", "Codex"],
    ["claude-code", "Claude Code"],
    ["gemini", "Gemini"],
  ]);
  assert.doesNotMatch(host.textContent ?? "", /Install the code-agents plugin/);

  await pick(host, "codex");
  assert.equal(vendor.provider, "codex");
  assert.equal(vendor.permission, "workspace-write");
  assert.equal(vendor.model, "");
  assert.ok(host.querySelector("#spawn-workspace"));
  assert.ok(host.querySelector("#spawn-name"));
  assert.ok(host.querySelector("#harness-model"));
  assert.equal(host.querySelector(".model-pick"), null);
  assert.doesNotMatch(host.textContent ?? "", /Shell access|Start from/);
  const permission = host.querySelector("#harness-permission") as HTMLSelectElement;
  assert.deepEqual(Array.from(permission.options).map((option) => [option.value, option.textContent?.trim()]), [
    ["read-only", "Read-only"],
    ["workspace-write", "Workspace write"],
  ]);
  assert.equal(permission.value, "workspace-write");
  assert.match(host.querySelector("#harness-model-hint")?.textContent ?? "", /Choose a workspace to load models\./);
  assert.match(host.textContent ?? "", /Default uses the harness's own model configuration\./);

  await pick(host, "claude-code");
  assert.equal(vendor.permission, "auto");
  assert.equal((host.querySelector("#harness-permission") as HTMLSelectElement).value, "auto");
});

test("the New bot form disables external backends when the gateway started with --no-full", async (t) => {
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    return new Response("{}");
  });
  const host = mount(t, config({ allow_full: false }));
  await pick(host, "codex");
  assert.match(host.textContent ?? "", /External bots are disabled by --no-full\./);
  assert.equal(host.querySelector("#harness-model-hint")?.textContent?.trim(), "");
  assert.equal((host.querySelector('button[type="submit"]') as HTMLButtonElement).disabled, true);
  await pick(host, "zettcode");
  assert.equal((host.querySelector('button[type="submit"]') as HTMLButtonElement).disabled, false);
  assert.deepEqual(calls, [], "a disabled external backend does not probe models");
});

test("a harness with no permission modes is shown as unavailable instead of posting an empty permission", async (t) => {
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    return new Response("{}");
  });
  // The shape `/api/config` returns for a harness this platform cannot host daemons for.
  const noModes: HarnessInfo = { ...codex, permissions: [], default_permission: null };
  const host = mount(t, config({ harnesses: [noModes, claude] }));
  await pick(host, "codex");
  assert.match(host.textContent ?? "", /This harness has no daemon permission modes\./);
  assert.equal(host.querySelector("#harness-model-hint")?.textContent?.trim(), "");
  assert.equal((host.querySelector('button[type="submit"]') as HTMLButtonElement).disabled, true);
  assert.deepEqual(calls, []);
});

test("changing the workspace while vendor models load keeps the probe and its catalog", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.after(() => t.mock.timers.runAll());
  const calls: string[] = [];
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => { release = resolve; });
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    await waiting;
    return new Response(JSON.stringify({ models: [{ id: "vendor-one", label: "Vendor One" }] }));
  });
  const host = mount(t, config({ harnesses: [], vendor_providers: ["codex"] }));
  await pick(host, "codex");
  assert.deepEqual(calls, ["/api/bots/vendor/models/codex"]);
  assert.match(host.querySelector("#vendor-model-hint")?.textContent ?? "", /Loading models…/);

  draft.workspace = "/work/project";
  await nextTick();
  release();
  await new Promise((resolve) => setImmediate(resolve));
  await nextTick();
  assert.equal(calls.length, 1, "a workspace edit neither cancels nor repeats the vendor probe");
  assert.deepEqual(
    Array.from((host.querySelector("#vendor-model") as HTMLSelectElement).options).map((option) => option.value),
    ["", "vendor-one"],
  );
  assert.match(host.textContent ?? "", /Default uses the provider's model configuration on the gateway machine\./);
});

test("harness models load for the chosen workspace after a debounce and a failure can be retried", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.after(() => t.mock.timers.runAll());
  const calls: string[] = [];
  let fail = true;
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    if (fail) return new Response(JSON.stringify({ error: { code: "server", message: "Model probe failed" } }), { status: 502 });
    return new Response(JSON.stringify({ models: [{ id: "gpt-5", label: "GPT-5" }], fallback: false }));
  });
  const host = mount(t);
  await pick(host, "codex");
  draft.workspace = "/work/project";
  await nextTick();
  assert.equal(calls.length, 0, "a workspace edit waits for the debounce");
  t.mock.timers.tick(349);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 0);
  t.mock.timers.tick(1);
  await new Promise((resolve) => setImmediate(resolve));
  await nextTick();
  assert.deepEqual(calls, ["/api/harnesses/codex/models?workspace=%2Fwork%2Fproject"]);
  assert.match(host.querySelector("#harness-model-hint")?.textContent ?? "", /Model probe failed/);

  const retry = Array.from(host.querySelectorAll("button")).find((button) => button.textContent?.trim() === "Retry loading models")!;
  fail = false;
  retry.click();
  await new Promise((resolve) => setImmediate(resolve));
  await nextTick();
  assert.equal(calls.length, 2);
  const model = host.querySelector("#harness-model") as HTMLSelectElement;
  assert.deepEqual(Array.from(model.options).map((option) => option.value), ["", "gpt-5"]);
  assert.match(model.options[1]?.textContent ?? "", /GPT-5/);
});

test("creating a harness bot posts the harness payload to the daemon spawn endpoint", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const calls: { url: string; body: unknown }[] = [];
  const created: Thread = {
    id: "codex-bot",
    kind: "daemon",
    name: "Review lead",
    handle: "review-lead",
    title: "",
    workspace: "/work/project",
    status: "idle",
    online: true,
    model: "gpt-5",
    effort: null,
    permission: "workspace-write",
    pid: 1,
    started_at: 0,
    updated_at: 0,
    preview: "",
    unread: 0,
    direct: true,
    locked: false,
    harness: "codex",
  };
  t.mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    calls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    if (url === "/api/daemons") return new Response(JSON.stringify({ thread: created }));
    if (url === "/api/threads") return new Response(JSON.stringify({ threads: [created] }));
    if (url.startsWith("/api/harnesses/")) return new Response(JSON.stringify({ models: [{ id: "gpt-5", label: "GPT-5" }], fallback: false }));
    throw new Error(`unexpected request ${url}`);
  });
  const oldThreads = lobby.threads;
  t.after(() => {
    lobby.threads = oldThreads;
    t.mock.timers.runAll();
    toasts.splice(0);
  });
  const host = mount(t);
  location.hash = "";
  await pick(host, "codex");
  draft.workspace = "/work/project";
  draft.name = "Review lead";
  draft.system_prompt = "Read each diff.";
  vendor.model = "gpt-5";
  await nextTick();
  const form = host.querySelector("form")!;
  form.dispatchEvent(new window.Event("submit", { cancelable: true }));
  await new Promise((resolve) => setImmediate(resolve));
  await nextTick();
  const spawn = calls.find((call) => call.url === "/api/daemons");
  assert.deepEqual(spawn?.body, {
    workspace: "/work/project",
    name: "Review lead",
    permission: "workspace-write",
    harness: "codex",
    model: "gpt-5",
    system_prompt: "Read each diff.",
  });
  assert.equal(calls.some((call) => call.url.startsWith("/api/bots/vendor")), false);
  assert.equal(host.querySelector(".errcard"), null);
  assert.equal(toasts.at(-1)?.text, "Bot created");
  assert.equal(location.hash, "#/chats/codex-bot");
  assert.equal(vendor.provider, "zettcode");
});

test("a harness bot needs a name and workspace before anything is posted", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.after(() => t.mock.timers.runAll());
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    return new Response("{}");
  });
  const host = mount(t);
  await pick(host, "codex");
  draft.name = "   ";
  draft.workspace = "/work/project";
  await nextTick();
  const form = host.querySelector("form")!;
  form.dispatchEvent(new window.Event("submit", { cancelable: true }));
  await nextTick();
  assert.equal(calls.length, 0);
  assert.match(host.querySelector(".errcard")?.textContent ?? "", /Enter text, not just spaces\./);

  draft.name = "Review lead";
  draft.workspace = " \n ";
  await nextTick();
  form.dispatchEvent(new window.Event("submit", { cancelable: true }));
  await nextTick();
  assert.equal(calls.length, 0);
  assert.match(host.querySelector(".errcard")?.textContent ?? "", /Enter text, not just spaces\./);
});
