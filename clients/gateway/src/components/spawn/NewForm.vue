<script setup lang="ts">
import { onMounted, ref } from "vue";
import { gateway } from "../../api/gateway";
import { t } from "../../i18n";
import { loadConfig } from "../../stores/config";
import { prefs, rememberWorkspace } from "../../stores/prefs";
import { go } from "../../stores/route";
import { draft, resetDraft, rolePayload } from "../../stores/spawn";
import { applyThreads, loadThreads, lobby, threadOf } from "../../stores/threads";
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

onMounted(() => void loadConfig());

async function start(event: SubmitEvent): Promise<void> {
  if (busy.value) return;
  failure.value = "";
  blankField.value = false;
  const body = rolePayload(draft);
  if (!body) {
    // Native required fields catch empty values; do not send fields that contain only whitespace either.
    const key = (["name", "workspace"] as const).find((field) => !draft[field].trim());
    const form = event.currentTarget as HTMLFormElement;
    blankField.value = true;
    (form.elements.namedItem(key ?? "") as HTMLElement | null)?.focus();
    return;
  }
  busy.value = true;
  try {
    // Full has no sandbox and no approval. Confirm the settings that will actually run.
    if (
      body.permission === "full" &&
      !(await confirmAction({
        title: t("Create a bot with full access?"),
        text: t("It will run commands as you in {folder}, with no sandbox and nobody to approve them. Model: {model}.", {
          folder: body.workspace,
          model: body.model || t("Default"),
        }),
        ok: t("Create bot"),
        danger: true,
      }))
    ) return;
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
        <SpawnTemplates />
        <SpawnExtra />
        <SpawnWhere />
        <SpawnModel />
        <SpawnShell />
        <div v-if="blankField" class="errcard" role="alert">{{ t("Enter text, not just spaces.") }}</div>
        <div v-if="failure" class="errcard" role="alert">
          <b>{{ t("Could not create the bot.") }}</b> {{ failure }}
        </div>
        <button class="btn block" type="submit" :disabled="busy">
          <span v-if="busy" class="spin" />
          {{ busy ? t("Creating bot…") : t("Create bot") }}
        </button>
        <div class="actions">
          <button class="btn sm ghost" type="button" @click="saveTemplate">{{ t("Save as template") }}</button>
          <button class="btn sm ghost" type="button" @click="resetDraft(); blankField = false; failure = ''">{{ t("Clear") }}</button>
        </div>
      </form>
    </div>
  </div>
</template>
