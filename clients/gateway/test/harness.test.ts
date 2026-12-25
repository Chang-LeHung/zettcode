import assert from "node:assert/strict";
import { test } from "node:test";
import {
  backendOptions,
  backendPermission,
  harnessPermission,
  harnessTitle,
  permissionLabel,
  vendorLabel,
} from "../src/lib/harness";
import type { HarnessInfo } from "../src/types";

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
const agy: HarnessInfo = {
  id: "agy",
  title: "AGY",
  permissions: ["auto"],
  default_permission: "auto",
  models: [],
  collaboration_modes: ["default"],
};
const harnesses = [codex, claude, agy];

test("backend choices put ZettCode first, then harnesses, then vendor providers no harness covers", () => {
  const options = backendOptions(harnesses, ["gemini", "codex", "claude", "mystery"]);
  assert.deepEqual(options.map(({ value, label }) => [value, label]), [
    ["zettcode", "ZettCode"],
    ["codex", "Codex"],
    ["claude-code", "Claude Code"],
    ["agy", "AGY"],
    ["gemini", "Gemini"],
    ["mystery", "mystery"],
  ]);
  assert.equal(options.find((option) => option.value === "codex")?.harness, codex);
  assert.equal(options.find((option) => option.value === "gemini")?.harness, undefined);
});

test("without harnesses, vendor providers still get their product labels", () => {
  assert.deepEqual(backendOptions([], ["gemini", "codex", "claude", "other"]).map((option) => option.label), [
    "ZettCode",
    "Gemini",
    "Codex",
    "Claude Code",
    "other",
  ]);
  assert.deepEqual(backendOptions().map((option) => option.value), ["zettcode"]);
});

test("a harness title comes from config and falls back to its id", () => {
  assert.equal(harnessTitle(harnesses, "claude-code"), "Claude Code");
  assert.equal(harnessTitle(harnesses, "unknown"), "unknown");
  assert.equal(harnessTitle(undefined, "codex"), "codex");
  assert.equal(harnessTitle(harnesses, null), "");
});

test("a harness keeps a permission it supports and otherwise takes its own default", () => {
  assert.equal(harnessPermission(codex, "read-only"), "read-only");
  assert.equal(harnessPermission(codex, "workspace"), "workspace-write");
  assert.equal(harnessPermission(claude, "deny"), "deny");
  assert.equal(harnessPermission(claude, "workspace"), "auto");
  assert.equal(harnessPermission(agy, "workspace"), "auto");
});

test("switching backends gives a harness a valid mode and a vendor provider a vendor mode", () => {
  assert.equal(backendPermission("codex", "workspace", harnesses), "workspace-write");
  assert.equal(backendPermission("claude-code", "read-only", harnesses), "auto");
  assert.equal(backendPermission("claude-code", "deny", harnesses), "deny");
  assert.equal(backendPermission("gemini", "auto", harnesses), "auto");
  assert.equal(backendPermission("zettcode", "read", harnesses), "read");
  // A legacy vendor provider that no harness represents falls back from a harness mode to a vendor mode.
  assert.equal(backendPermission("claude", "workspace-write", []), "workspace");
  assert.equal(backendPermission("claude", "read", []), "read");
});

test("vendor labels map the known providers and leave other ids as written", () => {
  assert.equal(vendorLabel("gemini"), "Gemini");
  assert.equal(vendorLabel("codex"), "Codex");
  assert.equal(vendorLabel("claude"), "Claude Code");
  assert.equal(vendorLabel("other"), "other");
});

test("harness permission modes have readable labels and unknown modes stay as written", () => {
  assert.equal(permissionLabel("read-only"), "Read-only");
  assert.equal(permissionLabel("workspace-write"), "Workspace write");
  assert.equal(permissionLabel("deny"), "Deny");
  assert.equal(permissionLabel("auto"), "Auto");
  assert.equal(permissionLabel("custom"), "custom");
});
