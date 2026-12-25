import assert from "node:assert/strict";
import { test } from "node:test";
import "./dom-setup";
import { createApp, nextTick } from "vue";
import SpawnShell from "../src/components/spawn/SpawnShell.vue";
import { applyTemplate, draft, harnessPayload, resetDraft, rolePayload, selectBackend, vendor, vendorPayload } from "../src/stores/spawn";
import type { HarnessInfo, SpawnForm } from "../src/types";

const input: SpawnForm = {
  name: " Review lead ",
  system_prompt: " Read each diff.\nExplain any risks. ",
  workspace: " /work/project ",
  model: " model ",
  effort: " high ",
  permission: "safe",
};

const codexHarness: HarnessInfo = {
  id: "codex",
  title: "Codex",
  permissions: ["read-only", "workspace-write"],
  default_permission: "workspace-write",
  models: [{ id: "gpt-5", label: "GPT-5" }],
  collaboration_modes: ["default", "plan"],
};

test("role creation sends standing responsibilities, not a first message or a resumed session", () => {
  const legacyDraft = { ...input, resume: "old-thread", message: "old-first-message" };
  assert.deepEqual(rolePayload(legacyDraft), {
    name: "Review lead",
    system_prompt: "Read each diff.\nExplain any risks.",
    workspace: "/work/project",
    model: "model",
    effort: "high",
    permission: "safe",
  });
});

test("the native New form can opt into Ask first without changing its default or enabling Full", async (t) => {
  Object.assign(globalThis, { Element: window.Element, SVGElement: window.SVGElement });
  resetDraft({ name: input.name, workspace: input.workspace });
  const host = document.createElement("div");
  const app = createApp(SpawnShell);
  app.mount(host);
  t.after(() => { app.unmount(); resetDraft(); });

  const group = host.querySelector('[role="radiogroup"]')!;
  const option = (label: string) => Array.from(group.querySelectorAll("button")).find((button) => button.textContent?.trim() === label)!;
  assert.equal(option("Sandboxed").getAttribute("aria-checked"), "true");
  assert.equal(option("Full").disabled, true);
  const ask = option("Ask first");
  assert.equal(ask.disabled, false);
  assert.equal(ask.type, "button");
  ask.click();
  await nextTick();
  assert.equal(ask.getAttribute("aria-checked"), "true");
  const hint = host.querySelector(`#${group.getAttribute("aria-describedby")}`);
  assert.match(hint?.textContent ?? "", /\/inbox.*same broker.*not in the Gateway.*once without a sandbox.*it is denied/);
  assert.equal(rolePayload(draft)?.permission, "ask");
});

test("vendor creation keeps native model, effort and permissions out of the payload", () => {
  assert.deepEqual(vendorPayload({ ...input, permission: "ask" }, { provider: "claude", model: " sonnet ", permission: "read" }), {
    provider: "claude",
    name: "Review lead",
    workspace: "/work/project",
    model: "sonnet",
    permission: "read",
    system_prompt: "Read each diff.\nExplain any risks.",
  });
  assert.equal(vendorPayload(input, { provider: "zettcode", model: "", permission: "workspace" }), null);
});

test("Gemini cannot inherit elevated permissions from another backend", () => {
  const withoutWorkspace = { ...input, workspace: "  " };
  const body = vendorPayload(withoutWorkspace, { provider: "gemini", model: " gemini-flash-latest ", permission: "full" });
  assert.equal(body?.workspace, "");
  assert.equal(vendorPayload(withoutWorkspace, { provider: "codex", model: "", permission: "read" }), null);
  assert.equal(body?.provider, "gemini");
  assert.equal(body?.model, "gemini-flash-latest");
  assert.equal(body?.permission, "read");
});

test("harness creation sends its own backend, permission and model, never native effort or shell level", () => {
  assert.deepEqual(
    harnessPayload(
      { ...input, permission: "ask", effort: " high " },
      { provider: " codex ", model: " gpt-5 ", permission: "workspace-write" },
    ),
    {
      workspace: "/work/project",
      name: "Review lead",
      permission: "workspace-write",
      harness: "codex",
      model: "gpt-5",
      system_prompt: "Read each diff.\nExplain any risks.",
    },
  );
  assert.deepEqual(
    harnessPayload(
      { ...input, system_prompt: " \n ", model: " ", effort: "high" },
      { provider: "codex", model: "  ", permission: "read-only" },
    ),
    { workspace: "/work/project", name: "Review lead", permission: "read-only", harness: "codex" },
  );
  assert.equal(harnessPayload({ ...input, workspace: "  " }, { provider: "codex", model: "", permission: "read-only" }), null);
  assert.equal(harnessPayload({ ...input, name: " \n " }, { provider: "codex", model: "", permission: "read-only" }), null);
  assert.equal(harnessPayload(input, { provider: "zettcode", model: "", permission: "workspace" }), null);
});

test("switching backends clears the model and starts each backend on a mode it supports", () => {
  try {
    resetDraft();
    selectBackend("codex", [codexHarness]);
    assert.deepEqual({ ...vendor }, { provider: "codex", model: "", permission: "workspace-write" });
    vendor.permission = "read-only";
    vendor.model = "gpt-5";
    selectBackend("zettcode", [codexHarness]);
    assert.deepEqual({ ...vendor }, { provider: "zettcode", model: "", permission: "read-only" });
    selectBackend("codex", [codexHarness]);
    assert.deepEqual({ ...vendor }, { provider: "codex", model: "", permission: "read-only" });
    selectBackend("claude", [codexHarness]);
    assert.deepEqual({ ...vendor }, { provider: "claude", model: "", permission: "workspace" });
  } finally {
    resetDraft();
  }
});

test("a role requires a non-blank name and workspace", () => {
  for (const field of ["name", "workspace"] as const) {
    assert.equal(rolePayload({ ...input, [field]: " \n " }), null, field);
  }
});

test("blank optional fields are omitted from role creation", () => {
  assert.deepEqual(rolePayload({ ...input, system_prompt: " \n ", model: " ", effort: " " }), {
    name: "Review lead",
    workspace: "/work/project",
    permission: "safe",
  });
});

test("templates keep the system prompt, but a legacy first message is not promoted to instructions", () => {
  const { name, model, effort, permission } = input;
  const template = { label: "Reviewer", name, model, effort, permission };
  resetDraft({ workspace: input.workspace });
  applyTemplate({ ...template, system_prompt: input.system_prompt });
  assert.equal(draft.system_prompt, input.system_prompt);
  const legacy = { ...template, message: "Review this one diff" };
  applyTemplate(legacy);
  assert.equal(draft.system_prompt, "");
  const body = rolePayload(draft);
  assert.ok(body);
  assert.ok(!("system_prompt" in body) && !("message" in body));
});
