// What the role creation form holds. It lives outside the form so leaving the page and coming back keeps what was typed.

import { reactive } from "vue";
import { backendPermission } from "../lib/harness";
import type { HarnessBotForm, HarnessInfo, SpawnForm, VendorBotForm, VendorProvider } from "../types";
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

/** The chosen backend and what belongs to it: `provider` is "zettcode", a harness id, or a vendor provider. */
export interface BackendChoice {
  provider: string;
  model: string;
  permission: string;
}

export const vendor = reactive<BackendChoice>({
  provider: "zettcode",
  model: "",
  permission: "workspace",
});

/** Switch backends: the old backend's model is cleared, and a harness starts on one of its own permission modes. */
export function selectBackend(value: string, harnesses: HarnessInfo[] = []): void {
  const permission = backendPermission(value, vendor.permission, harnesses);
  vendor.provider = value;
  vendor.model = "";
  vendor.permission = permission;
}

/** A legacy plugin vendor bot: its own provider payload, with no ZettCode model, effort or shell level inside. */
export function vendorPayload(form: SpawnForm, choice: BackendChoice): VendorBotForm | null {
  const provider = choice.provider;
  if (!provider || provider === "zettcode") return null;
  const common = provider === "gemini"
    ? { name: form.name.trim(), workspace: "", system_prompt: form.system_prompt.trim() }
    : rolePayload(form);
  if (!common?.name) return null;
  return {
    provider: provider as VendorProvider,
    workspace: common.workspace,
    name: common.name,
    permission: provider === "gemini" ? "read" : (choice.permission as VendorBotForm["permission"]),
    ...(choice.model.trim() ? { model: choice.model.trim() } : {}),
    ...(common.system_prompt ? { system_prompt: common.system_prompt } : {}),
  };
}

/** An external harness daemon: its harness, its own permission mode, and only the optional fields that were given. */
export function harnessPayload(form: SpawnForm, choice: BackendChoice): HarnessBotForm | null {
  const harness = choice.provider.trim();
  const workspace = form.workspace.trim();
  const name = form.name.trim();
  if (!harness || harness === "zettcode" || !workspace || !name) return null;
  const system_prompt = form.system_prompt.trim();
  const model = choice.model.trim();
  return {
    workspace,
    name,
    permission: choice.permission,
    harness,
    ...(model ? { model } : {}),
    ...(system_prompt ? { system_prompt } : {}),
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
