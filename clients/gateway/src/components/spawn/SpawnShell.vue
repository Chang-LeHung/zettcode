<script setup lang="ts">
import { computed, useId } from "vue";
import { t } from "../../i18n";
import { settings } from "../../stores/config";
import { draft } from "../../stores/spawn";
import Segmented from "../common/Segmented.vue";

const hintId = useId();
const allowFull = computed(() => settings.data?.allow_full === true);
const options = computed(() => [
  { value: "deny", label: t("No shell") },
  { value: "ask", label: t("Ask first") },
  { value: "safe", label: t("Sandboxed") },
  { value: "full", label: t("Full"), disabled: !allowFull.value },
]);
const hint = computed(
  () =>
    ({
      deny: t("It can read and edit files and talk, but never runs a command."),
      ask: t("Approve each command in Needs you in a terminal on the same broker, not in the Gateway. You can allow once or upgrade shell permission there; without an eligible listener, it is denied."),
      safe: t("Every command runs in a sandbox: it writes only the workspace, credentials are hidden, the network is open."),
      full: t("Commands run with your account's full access: no sandbox, no approval, no network limit."),
    })[draft.permission] ?? "",
);
</script>

<template>
  <div class="card">
    <div class="card-title">{{ t("Shell access") }}</div>
    <Segmented v-model="draft.permission" :options="options" :label="t('Shell access')" :aria-describedby="hintId" />
    <p :id="hintId" class="card-hint" :class="{ warn: draft.permission === 'full' || draft.permission === 'ask' }" aria-live="polite">{{ hint }}</p>
    <p v-if="!allowFull" class="card-hint">{{ t("Full access is turned off. It was started with --no-full.") }}</p>
  </div>
</template>
