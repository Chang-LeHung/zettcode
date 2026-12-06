import assert from "node:assert/strict";
import { test } from "node:test";
import "./dom-setup";
import { applyTemplate, draft, resetDraft, rolePayload, vendorPayload } from "../src/stores/spawn";
import type { SpawnForm } from "../src/types";

const input: SpawnForm = {
  name: " Review lead ",
  system_prompt: " Read each diff.\nExplain any risks. ",
  workspace: " /work/project ",
  model: " model ",
  effort: " high ",
  permission: "safe",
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

test("vendor creation keeps native model, effort and permissions out of the payload", () => {
  assert.deepEqual(vendorPayload(input, { provider: "claude", model: " sonnet ", permission: "read" }), {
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
