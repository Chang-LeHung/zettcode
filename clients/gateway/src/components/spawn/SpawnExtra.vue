<script setup lang="ts">
import { t } from "../../i18n";
import { draft } from "../../stores/spawn";
</script>

<template>
  <div class="card">
    <div class="field-row stack">
      <label for="spawn-name">{{ t("Bot name (required)") }}</label>
      <input id="spawn-name" v-model="draft.name" name="name" type="text" maxlength="40" autocomplete="off" required />
    </div>
    <div class="field-row stack">
      <label for="spawn-system-prompt">{{ t("System prompt (optional)") }}</label>
      <p id="spawn-system-prompt-hint" class="role-field-hint">{{ t("Give this bot instructions to follow throughout its conversation. Leave blank for no extra instructions, and send your first message in the chat after creating the bot.") }}</p>
      <textarea id="spawn-system-prompt" v-model="draft.system_prompt" name="system_prompt" rows="3" aria-describedby="spawn-system-prompt-hint" />
    </div>
  </div>
</template>

<style>
.role-field-hint { margin: 0 0 6px; color: var(--muted); font-size: 0.8rem; }
</style>
