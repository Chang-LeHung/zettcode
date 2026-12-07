// What the role creation form holds. It lives outside the form so leaving the page and coming back keeps what was typed.

import { reactive } from "vue";
import type { SpawnForm, VendorBotForm, VendorProvider } from "../types";
import { prefs, type Template } from "./prefs";

const blank = (): SpawnForm => ({
  workspace: "",
  model: prefs.defaults.model,
  effort: prefs.defaults.effort,
  permission: prefs.defaults.permission || "safe",
  name: "",
  system_prompt: "",
});

export const draft = reactive<SpawnForm>(blank());
export const vendor = reactive({
  provider: "zettcode" as VendorProvider | "zettcode",
  model: "",
  permission: "workspace" as VendorBotForm["permission"],
});

export function vendorPayload(form: SpawnForm, choice: typeof vendor): VendorBotForm | null {
  const common = choice.provider === "gemini"
    ? { name: form.name.trim(), workspace: "", system_prompt: form.system_prompt.trim() }
    : rolePayload(form);
  if (!common?.name || choice.provider === "zettcode") return null;
  return {
    provider: choice.provider,
    workspace: common.workspace,
    name: common.name,
    permission: choice.provider === "gemini" ? "read" : choice.permission,
    ...(choice.model.trim() ? { model: choice.model.trim() } : {}),
    ...(common.system_prompt ? { system_prompt: common.system_prompt } : {}),
  };
}

export function resetDraft(changes: Partial<SpawnForm> = {}): void {
  Object.assign(draft, blank(), changes);
  Object.assign(vendor, { provider: "zettcode", model: "", permission: "workspace" });
}

export function applyTemplate(template: Template): void {
  Object.assign(draft, {
    name: template.name,
    model: template.model,
    effort: template.effort,
    permission: template.permission,
    // Older templates held a first message, not standing instructions. Do not reuse it as a system prompt.
    system_prompt: template.system_prompt ?? "",
  });
}

/** Only the name and workspace are required; omit optional text fields when blank. */
export function rolePayload(form: SpawnForm) {
  const workspace = form.workspace.trim();
  const name = form.name.trim();
  if (!workspace || !name) return null;
  const system_prompt = form.system_prompt.trim();
  const model = form.model.trim();
  const effort = form.effort.trim();
  return {
    workspace,
    name,
    permission: form.permission,
    ...(system_prompt ? { system_prompt } : {}),
    ...(model ? { model } : {}),
    ...(effort ? { effort } : {}),
  };
}

export const BUILT_IN_TEMPLATES: Template[] = [
  { label: "Reviewer", name: "reviewer", model: "", effort: "", permission: "safe", system_prompt: "Review code changes and report concrete problems." },
  { label: "Explorer", name: "explorer", model: "", effort: "", permission: "safe", system_prompt: "Find where features are implemented and explain how they work." },
];
