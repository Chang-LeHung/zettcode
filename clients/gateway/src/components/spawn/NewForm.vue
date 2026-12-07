<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { gateway } from "../../api/gateway";
import { ApiError } from "../../api/http";
import { t } from "../../i18n";
import { loadConfig, settings } from "../../stores/config";
import { prefs, rememberWorkspace } from "../../stores/prefs";
import { go } from "../../stores/route";
import { draft, resetDraft, rolePayload, vendor, vendorPayload } from "../../stores/spawn";
import { applyThreads, loadCreatedBot, loadThreads, lobby, threadOf } from "../../stores/threads";
import { toast } from "../../stores/ui";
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
const vendorSelected = computed(() => vendor.provider !== "zettcode");
const installed = computed(() => settings.data?.vendor_providers);
const vendorUnavailable = computed(() => {
  const provider = vendor.provider;
  return provider !== "zettcode" && (settings.data?.allow_full !== true || installed.value?.includes(provider) === false);
});

const models = ref<{ id: string; label: string }[]>([]);
const modelsLoading = ref(false);
const modelsError = ref("");
const modelsAttempt = ref(0);

watch([() => vendor.provider, vendorUnavailable, modelsAttempt], async ([provider, unavailable], _, onCleanup) => {
  models.value = [];
  modelsError.value = "";
  modelsLoading.value = false;
  if (provider === "zettcode" || unavailable) return;
  let current = true;
  onCleanup(() => { current = false; });
  modelsLoading.value = true;
  try {
    const result = await gateway.vendorModels(provider);
    if (current) models.value = result.models;
  } catch (error) {
    if (current) modelsError.value = error instanceof Error ? error.message : String(error);
  } finally {
    if (current) modelsLoading.value = false;
  }
}, { immediate: true });

onMounted(() => void loadConfig());

async function start(event: SubmitEvent): Promise<void> {
  if (busy.value) return;
  failure.value = "";
  blankField.value = false;
  const external = vendorPayload(draft, vendor);
  const body = external ?? rolePayload(draft);
  if (!body) {
    // Native required fields catch empty values; do not send fields that contain only whitespace either.
    const key = (["name", "workspace"] as const).find((field) => !draft[field].trim());
    const form = event.currentTarget as HTMLFormElement;
    blankField.value = true;
    (form.elements.namedItem(key ?? "") as HTMLElement | null)?.focus();
    return;
  }
  if (vendorUnavailable.value) return;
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
    if (external) {
      const { bot } = await gateway.createVendorBot(external);
      if (external.workspace) rememberWorkspace(external.workspace);
      await loadCreatedBot(bot.id);
      toast(t("Bot created"));
      resetDraft();
      go("chats", bot.id);
      return;
    }
    const made = await gateway.spawn(body);
    rememberWorkspace(made.thread?.workspace ?? body.workspace);
    // The spawn response already identifies an owned role, even if the list refresh fails.
    await loadThreads().catch(() => {
      if (made.thread && !threadOf(made.thread.id)) applyThreads([made.thread, ...lobby.threads]);
    });
    toast(t("Bot created"));
    resetDraft();
    go("chats", made.thread?.id ?? "");
  } catch (error) {
    if (external && error instanceof ApiError && error.code === "start_failed" && error.body.bot_id) {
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
          <select id="bot-provider" v-model="vendor.provider" name="provider" :disabled="busy" @change="vendor.model = ''; failure = ''">
            <option value="zettcode">ZettCode</option>
            <option value="codex" :disabled="installed?.includes('codex') === false">Codex</option>
            <option value="claude" :disabled="installed?.includes('claude') === false">Claude Code</option>
            <option value="gemini" :disabled="installed?.includes('gemini') === false">Gemini</option>
          </select>
          <p v-if="installed?.length === 0" class="card-hint" role="status">
            {{ t("Install the code-agents plugin on the gateway to use vendor bots.") }}
          </p>
          <p v-else-if="vendorUnavailable" class="card-hint" role="status">
            {{ settings.data?.allow_full === false ? t("Vendor bots are disabled by --no-full.") : t("Vendor bot availability could not be confirmed.") }}
          </p>
        </div>
        <SpawnTemplates v-if="!vendorSelected" />
        <SpawnExtra />
        <SpawnWhere v-if="vendor.provider !== 'gemini'" />
        <template v-if="!vendorSelected">
          <SpawnModel />
          <SpawnShell />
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
        <button class="btn block" type="submit" :disabled="busy || vendorUnavailable">
          <span v-if="busy" class="spin" />
          {{ busy ? t("Creating bot…") : t("Create bot") }}
        </button>
        <div class="actions">
          <button v-if="!vendorSelected" class="btn sm ghost" type="button" @click="saveTemplate">{{ t("Save as template") }}</button>
          <button class="btn sm ghost" type="button" @click="resetDraft(); blankField = false; failure = ''">{{ t("Clear") }}</button>
        </div>
      </form>
    </div>
  </div>
</template>
