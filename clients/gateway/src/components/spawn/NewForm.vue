<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { gateway } from "../../api/gateway";
import { ApiError } from "../../api/http";
import { t } from "../../i18n";
import { backendOptions, isExternalHarness, permissionLabel } from "../../lib/harness";
import { loadConfig, settings } from "../../stores/config";
import { prefs, rememberWorkspace } from "../../stores/prefs";
import { go } from "../../stores/route";
import {
  draft,
  harnessPayload,
  resetDraft,
  rolePayload,
  selectBackend,
  vendor,
  vendorPayload,
} from "../../stores/spawn";
import { applyThreads, loadCreatedBot, loadThreads, lobby, threadOf } from "../../stores/threads";
import { toast } from "../../stores/ui";
import type { HarnessInfo, HarnessModel, VendorProvider } from "../../types";
import PageBar from "../common/PageBar.vue";
import { confirmAction } from "../sheets/sheets";
import SpawnExtra from "./SpawnExtra.vue";
import SpawnModel from "./SpawnModel.vue";
import SpawnShell from "./SpawnShell.vue";
import SpawnTemplates from "./SpawnTemplates.vue";
import SpawnWhere from "./SpawnWhere.vue";

const busy = ref(false);
const failure = ref("");
const blankField = ref(false);

const harnesses = computed<HarnessInfo[]>(() =>
  (settings.data?.harnesses ?? []).filter((harness) => isExternalHarness(harness.id)),
);
const providers = computed<VendorProvider[]>(() => settings.data?.vendor_providers ?? []);
const backends = computed(() => backendOptions(harnesses.value, providers.value));
const nativeSelected = computed(() => vendor.provider === "zettcode");
const selectedHarness = computed(() => harnesses.value.find((harness) => harness.id === vendor.provider));
const vendorSelected = computed(() => !nativeSelected.value && !selectedHarness.value);
const externalSelected = computed(() => !nativeSelected.value);
const geminiSelected = computed(() => vendorSelected.value && vendor.provider === "gemini");
const harnessPermissions = computed(() => selectedHarness.value?.permissions ?? []);
const noBackends = computed(() => !!settings.data && harnesses.value.length === 0 && providers.value.length === 0);
const backendUnavailable = computed(() => {
  if (nativeSelected.value) return false;
  if (selectedHarness.value) return settings.data?.allow_full !== true || harnessPermissions.value.length === 0;
  return settings.data?.allow_full !== true || !providers.value.includes(vendor.provider as VendorProvider);
});
const unavailableHint = computed(() => {
  if (settings.data?.allow_full === false) return t("External bots are disabled by --no-full.");
  if (selectedHarness.value && harnessPermissions.value.length === 0) return t("This harness has no daemon permission modes.");
  return t("External bot availability could not be confirmed.");
});

const models = ref<HarnessModel[]>([]);
const modelsLoading = ref(false);
const modelsError = ref("");
const modelsAttempt = ref(0);
/** Identifies the newest model load, so a late answer from a superseded backend is ignored. */
let modelsRun = 0;

onBeforeUnmount(() => { modelsRun += 1; });

const harnessModelHint = computed(() => {
  if (backendUnavailable.value) return "";
  if (modelsLoading.value) return t("Loading models…");
  if (modelsError.value) return modelsError.value;
  if (!draft.workspace.trim()) return t("Choose a workspace to load models.");
  return "";
});

// Harness models depend on the workspace and may start a vendor runtime, so workspace edits are debounced.
// A backend change or a Retry loads immediately, and changing backends never leaves the old backend's catalog shown.
watch(
  [() => vendor.provider, () => draft.workspace, () => backendUnavailable.value, modelsAttempt],
  ([backend, workspace, unavailable, attempt], previous, onCleanup) => {
    const harness = selectedHarness.value;
    const backendChanged = !previous || previous[0] !== backend;
    const retried = !!previous && previous[3] !== attempt;
    const becameAvailable = !!previous && previous[2] !== unavailable;
    // A workspace edit only matters to a harness catalog: a vendor probe that is running keeps its result and loading state.
    if (!harness && !backendChanged && !retried && !becameAvailable) return;
    const run = ++modelsRun;
    models.value = [];
    modelsError.value = "";
    modelsLoading.value = false;
    if (backend === "zettcode" || unavailable) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    onCleanup(() => {
      if (timer !== undefined) clearTimeout(timer);
    });
    if (!harness) {
      modelsLoading.value = true;
      void gateway.vendorModels(backend as VendorProvider)
        .then((result) => { if (run === modelsRun) models.value = result.models; })
        .catch((error: unknown) => {
          if (run === modelsRun) modelsError.value = error instanceof Error ? error.message : String(error);
        })
        .finally(() => {
          if (run === modelsRun) modelsLoading.value = false;
        });
      return;
    }
    const path = workspace.trim();
    if (!path) return;
    modelsLoading.value = true;
    const load = async (): Promise<void> => {
      try {
        const result = await gateway.harnessModels(harness.id, path);
        if (run === modelsRun) models.value = result.models;
      } catch (error) {
        if (run === modelsRun) modelsError.value = error instanceof Error ? error.message : String(error);
      } finally {
        if (run === modelsRun) modelsLoading.value = false;
      }
    };
    if (backendChanged || retried || becameAvailable) void load();
    else timer = setTimeout(() => void load(), 350);
  },
  { immediate: true },
);

onMounted(() => void loadConfig());

function changeBackend(event: Event): void {
  selectBackend((event.target as HTMLSelectElement).value, harnesses.value);
  failure.value = "";
}

async function start(event: SubmitEvent): Promise<void> {
  if (busy.value) return;
  failure.value = "";
  blankField.value = false;
  const harness = selectedHarness.value;
  const vendorForm = vendorSelected.value ? vendorPayload(draft, vendor) : null;
  const body = harness ? harnessPayload(draft, vendor) : vendorForm ?? rolePayload(draft);
  if (!body) {
    // Native required fields catch empty values; do not send fields that contain only whitespace either.
    const key = (["name", "workspace"] as const).find((field) => !draft[field].trim());
    const form = event.currentTarget as HTMLFormElement;
    blankField.value = true;
    (form.elements.namedItem(key ?? "") as HTMLElement | null)?.focus();
    return;
  }
  if (backendUnavailable.value) return;
  const launch = body;
  busy.value = true;
  try {
    // Full has no sandbox and no approval. Confirm the settings that will actually run.
    if (
      launch.permission === "full" &&
      !(await confirmAction({
        title: t("Create a bot with full access?"),
        text: t("It will run commands as you in {folder}, with no sandbox and nobody to approve them. Model: {model}.", {
          folder: launch.workspace,
          model: launch.model || t("Default"),
        }),
        ok: t("Create bot"),
        danger: true,
      }))
    ) return;
    if (vendorForm) {
      const { bot } = await gateway.createVendorBot(vendorForm);
      if (vendorForm.workspace) rememberWorkspace(vendorForm.workspace);
      await loadCreatedBot(bot.id);
      toast(t("Bot created"));
      resetDraft();
      go("chats", bot.id);
      return;
    }
    const made = await gateway.spawn(launch);
    rememberWorkspace(made.thread?.workspace ?? launch.workspace);
    // The spawn response already identifies an owned role, even if the list refresh fails.
    await loadThreads().catch(() => {
      if (made.thread && !threadOf(made.thread.id)) applyThreads([made.thread, ...lobby.threads]);
    });
    toast(t("Bot created"));
    resetDraft();
    go("chats", made.thread?.id ?? "");
  } catch (error) {
    if (vendorForm && error instanceof ApiError && error.code === "start_failed" && error.body.bot_id) {
      // Registration succeeded. Take the person to the saved bot rather than inviting a duplicate create.
      await loadCreatedBot(error.body.bot_id);
      toast(error.message, "bad");
      resetDraft();
      go("chats", error.body.bot_id);
      return;
    }
    failure.value = error instanceof Error ? error.message : String(error);
  } finally {
    busy.value = false;
  }
}

function saveTemplate(): void {
  const label = draft.name.trim() || t("Template {number}", { number: prefs.templates.length + 1 });
  prefs.templates.push({
    label,
    name: draft.name,
    model: draft.model,
    effort: draft.effort,
    permission: draft.permission,
    system_prompt: draft.system_prompt,
  });
  toast(t("Saved as a template"));
}
</script>

<template>
  <PageBar :title="t('New bot')" />
  <div class="page">
    <div class="page-inner">
      <form class="new-form" method="post" :aria-label="t('New bot')" @submit.prevent="start" @input="blankField = false">
        <div class="card">
          <label class="card-title" for="bot-provider">{{ t("Backend") }}</label>
          <select id="bot-provider" :value="vendor.provider" name="provider" :disabled="busy" @change="changeBackend">
            <option v-for="option in backends" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
          <p v-if="noBackends" class="card-hint" role="status">
            {{ t("Install the code-agents plugin on the gateway to use vendor bots.") }}
          </p>
          <p v-else-if="externalSelected && backendUnavailable" class="card-hint" role="status">
            {{ unavailableHint }}
          </p>
        </div>
        <SpawnTemplates v-if="nativeSelected" />
        <SpawnExtra />
        <SpawnWhere v-if="!geminiSelected" />
        <template v-if="nativeSelected">
          <SpawnModel />
          <SpawnShell />
        </template>
        <template v-else-if="selectedHarness">
          <div class="card">
            <label class="card-title" for="harness-model">{{ t("Model") }}</label>
            <select id="harness-model" v-model="vendor.model" name="model" :disabled="busy" aria-describedby="harness-model-hint">
              <option value="">{{ t("Default") }}</option>
              <option v-if="vendor.model && !models.some((model) => model.id === vendor.model)" :value="vendor.model">{{ vendor.model }}</option>
              <option v-for="model in models" :key="model.id" :value="model.id">{{ model.label === model.id ? model.label : `${model.label} (${model.id})` }}</option>
            </select>
            <p id="harness-model-hint" class="card-hint" role="status">{{ harnessModelHint }}</p>
            <button v-if="modelsError" type="button" class="btn sm ghost" :disabled="busy" @click="modelsAttempt++">
              {{ t("Retry loading models") }}
            </button>
            <p class="card-hint">{{ t("Default uses the harness's own model configuration.") }}</p>
          </div>
          <div class="card">
            <label class="card-title" for="harness-permission">{{ t("Permission") }}</label>
            <select id="harness-permission" v-model="vendor.permission" name="permission" :disabled="busy" aria-describedby="harness-permission-hint">
              <option v-for="mode in harnessPermissions" :key="mode" :value="mode">{{ t(permissionLabel(mode)) }}</option>
            </select>
            <p id="harness-permission-hint" class="card-hint" aria-live="polite">
              {{ t("This is the harness's own permission mode, not the ZettCode sandbox.") }}
            </p>
          </div>
        </template>
        <div v-else class="card">
          <label class="card-title" for="vendor-model">{{ t("Model") }}</label>
          <select id="vendor-model" v-model="vendor.model" name="model" :disabled="busy" aria-describedby="vendor-model-hint">
            <option value="">{{ t("Default") }}</option>
            <option v-if="vendor.model && !models.some((model) => model.id === vendor.model)" :value="vendor.model">{{ vendor.model }}</option>
            <option v-for="model in models" :key="model.id" :value="model.id">{{ model.label === model.id ? model.label : `${model.label} (${model.id})` }}</option>
          </select>
          <p id="vendor-model-hint" class="card-hint" role="status">
            {{ modelsLoading ? t("Loading models…") : modelsError || (vendor.provider !== 'gemini' ? t("Default uses the provider's model configuration on the gateway machine.") : "") }}
          </p>
          <button v-if="modelsError" type="button" class="btn sm ghost" :disabled="busy" @click="modelsAttempt++">
            {{ t("Retry loading models") }}
          </button>
          <p v-if="vendor.provider === 'gemini'" class="card-hint">
            {{ t("Gemini is text-only and cannot access files or run commands. Set GEMINI_API_KEY or GOOGLE_API_KEY on the gateway server.") }}
          </p>
          <template v-else>
            <label class="card-title" for="vendor-permission">{{ t("Permission") }}</label>
            <select id="vendor-permission" v-model="vendor.permission" name="permission" aria-describedby="vendor-permission-hint">
              <option value="read">{{ t("Read") }}</option>
              <option value="workspace">{{ t("Workspace") }}</option>
              <option value="full">{{ t("Full") }}</option>
            </select>
            <p id="vendor-permission-hint" class="card-hint" aria-live="polite">
              {{ t("Vendor permissions are not the ZettCode sandbox.") }}
              <template v-if="vendor.provider === 'claude' && vendor.permission === 'read'">
                {{ t("Claude Code Read uses Plan Mode: private replies work, but group replies are blocked. Choose Workspace if the bot needs to reply in groups.") }}
              </template>
            </p>
          </template>
        </div>
        <div v-if="blankField" class="errcard" role="alert">{{ t("Enter text, not just spaces.") }}</div>
        <div v-if="failure" class="errcard" role="alert">
          <b>{{ t("Could not create the bot.") }}</b> {{ failure }}
        </div>
        <button class="btn block" type="submit" :disabled="busy || backendUnavailable">
          <span v-if="busy" class="spin" />
          {{ busy ? t("Creating bot…") : t("Create bot") }}
        </button>
        <div class="actions">
          <button v-if="nativeSelected" class="btn sm ghost" type="button" @click="saveTemplate">{{ t("Save as template") }}</button>
          <button class="btn sm ghost" type="button" @click="resetDraft(); blankField = false; failure = ''">{{ t("Clear") }}</button>
        </div>
      </form>
    </div>
  </div>
</template>
