// Pure helpers for external harness backends: the choices the New bot form offers, and the labels it shows.

import type { HarnessInfo } from "../types";

/** What a legacy vendor bot's permission select offers. Harness modes are the harness's own and never these. */
export const VENDOR_PERMISSIONS = ["read", "workspace", "full"] as const;

const VENDOR_LABELS: Record<string, string> = { gemini: "Gemini", codex: "Codex", claude: "Claude Code" };
const VENDOR_HARNESS_IDS: Record<string, string[]> = { gemini: ["gemini"], codex: ["codex"], claude: ["claude", "claude-code"] };
const PERMISSION_LABELS: Record<string, string> = {
  "read-only": "Read-only",
  "workspace-write": "Workspace write",
  deny: "Deny",
  auto: "Auto",
};

export interface BackendOption {
  value: string;
  label: string;
  harness?: HarnessInfo;
}

/** The label a vendor provider is shown by in the Backend select; an unknown provider is shown as written. */
export function vendorLabel(provider: string): string {
  return VENDOR_LABELS[provider] ?? provider;
}

/** Whether an installed harness already represents a vendor provider, by id or by the name it is shown under. */
function harnessRepresentsVendor(provider: string, harnesses: HarnessInfo[]): boolean {
  const ids = new Set([provider, ...(VENDOR_HARNESS_IDS[provider] ?? [])]);
  const label = vendorLabel(provider).toLowerCase();
  return harnesses.some((harness) => ids.has(harness.id) || harness.title.trim().toLowerCase() === label);
}

/** Whether an id names an external harness: ZettCode's own daemons and vendor bots are not external harnesses. */
export function isExternalHarness(id: string | null | undefined): id is string {
  return !!id && id !== "zettcode";
}

/** Backend choices: ZettCode first, then every installed harness, then vendor providers no harness already covers. */
export function backendOptions(harnesses: HarnessInfo[] = [], vendors: string[] = []): BackendOption[] {
  return [
    { value: "zettcode", label: "ZettCode" },
    ...harnesses
      .filter((harness) => isExternalHarness(harness.id))
      .map((harness) => ({ value: harness.id, label: harness.title || harness.id, harness })),
    ...vendors
      .filter((provider) => !harnessRepresentsVendor(provider, harnesses))
      .map((provider) => ({ value: provider, label: vendorLabel(provider) })),
  ];
}

/** A harness's title from config, falling back to the id when config does not list it (or has not loaded). */
export function harnessTitle(harnesses: HarnessInfo[] | undefined, id: string | null | undefined): string {
  if (!isExternalHarness(id)) return "";
  return harnesses?.find((harness) => harness.id === id)?.title || id;
}

/** A harness keeps the chosen mode when it supports it; otherwise it starts at its own default. */
export function harnessPermission(harness: HarnessInfo, current: string): string {
  const permissions = harness.permissions ?? [];
  if (permissions.includes(current)) return current;
  const preferred = harness.default_permission ?? "";
  return preferred && permissions.includes(preferred) ? preferred : (permissions[0] ?? "");
}

/** The permission a backend starts with: a harness gets a valid mode of its own, a vendor provider a vendor mode. */
export function backendPermission(backend: string, current: string, harnesses: HarnessInfo[] = []): string {
  const harness = harnesses.find((entry) => isExternalHarness(entry.id) && entry.id === backend);
  if (harness) return harnessPermission(harness, current);
  if (backend === "zettcode" || backend === "gemini") return current;
  return (VENDOR_PERMISSIONS as readonly string[]).includes(current) ? current : "workspace";
}

/** Human-readable labels for harness permission modes; a mode with no label is shown as written. */
export function permissionLabel(mode: string): string {
  return PERMISSION_LABELS[mode] ?? mode;
}
