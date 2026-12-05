<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { t } from "../../i18n";
import { INBOX_FILTERS, selectInbox, type InboxFilter } from "../../lib/inbox";
import { attachPull, THRESHOLD, type Pull } from "../../lib/pull";
import { auth } from "../../stores/auth";
import { href, route } from "../../stores/route";
import { loadThreads, lobby } from "../../stores/threads";
import { graph, loadGraph } from "../../stores/graph";
import { groupArg, groupNameOf, isGroupArg, membersOf, unreadOf } from "../../stores/groups";
import ConnectionBanner from "../shell/ConnectionBanner.vue";
import PaneHeader from "../shell/PaneHeader.vue";
import GroupRow from "../groups/GroupRow.vue";
import ChatRow from "./ChatRow.vue";
import Icon from "../common/Icon.vue";
import NewGroupSheet from "../groups/NewGroupSheet.vue";
import { openSheet, toast } from "../../stores/ui";
import SearchBox from "./SearchBox.vue";
import Skeleton from "../common/Skeleton.vue";
import { search } from "./search";

const filter = ref<InboxFilter>("All");
const inbox = computed(() =>
  selectInbox(lobby.threads, graph.groups, filter.value, search.value, unreadOf,
    (group) => membersOf(group).map((member) => member.name),
  ),
);
const showArchived = ref(false);
const open = computed(() => {
  if (route.nav !== "chats") return "";
  return isGroupArg(route.arg) ? groupArg(groupNameOf(route.arg)) : route.arg;
});
const empty = computed(() => {
  if (inbox.value.pinned.length || inbox.value.recent.length) return null;
  if (search.value.trim()) return ["No conversations found", "Try a different search or filter."] as const;
  if (filter.value === "Unread") return ["No unread conversations", "New messages will appear here."] as const;
  if (filter.value === "Groups") return ["No groups yet", auth.readOnly ? "" : "Create a group to bring multiple sessions into one conversation."] as const;
  if (inbox.value.archived.length) {
    return showArchived.value ? null : ["No active conversations", "Open Archived to find conversations you’ve put away."] as const;
  }
  return ["No conversations yet", auth.readOnly ? "" : "Create a bot or a group to start chatting."] as const;
});

async function newGroup(event: MouseEvent): Promise<void> {
  const button = event.currentTarget as HTMLButtonElement;
  await openSheet(t("New group"), NewGroupSheet);
  button.focus();
}

// Pull the list down on a phone to read it again, which is what a person does when it looks out of date.
const list = ref<HTMLElement | null>(null);
const pull = ref<Pull | null>(null);
const refreshing = ref(false);
const indicator = computed(() => (refreshing.value ? THRESHOLD / 2 : (pull.value?.distance ?? 0)));
let detach: (() => void) | undefined;
onMounted(() => {
  if (!list.value) return;
  detach = attachPull(list.value, {
    change: (next) => (pull.value = next),
    refresh: async () => {
      refreshing.value = true;
      try {
        await Promise.all([loadThreads(), loadGraph()]);
      } catch {
        toast(t("Could not refresh."), "bad");
      } finally {
        refreshing.value = false;
      }
    },
  });
});
onBeforeUnmount(() => detach?.());
</script>

<template>
  <PaneHeader :title="t('Chats')" />
  <div v-if="!auth.readOnly" class="inbox-actions">
    <a class="btn" :href="href('new')"><Icon name="plus" size="sm" />{{ t("New bot") }}</a>
    <button class="btn ghost" type="button" aria-haspopup="dialog" @click="newGroup">
      <Icon name="users" size="sm" />{{ t("New group") }}
    </button>
  </div>
  <SearchBox v-model="search" />
  <div class="inbox-filters" role="group" :aria-label="t('Filter conversations')">
    <button v-for="option in INBOX_FILTERS" :key="option" type="button" :aria-pressed="filter === option" @click="filter = option">
      {{ t(option) }}
    </button>
  </div>
  <ConnectionBanner />
  <div ref="list" class="pane-list" :class="{ pulling: pull !== null }">
    <div class="pull-indicator" :style="{ height: `${indicator}px` }" aria-hidden="true">
      <span v-if="refreshing" class="spin" /><Icon v-else-if="indicator > 0" name="chevron" size="sm" :class="{ ready: pull?.ready }" />
    </div>
    <Skeleton v-if="!lobby.loaded" kind="rows" :count="8" />
    <template v-else>
      <div v-if="empty" class="empty" role="status">
        <b>{{ t(empty[0]) }}</b>
        <span v-if="empty[1]">{{ t(empty[1]) }}</span>
      </div>
      <h2 v-if="inbox.pinned.length" class="pane-group inbox-heading">{{ t("Pinned") }}</h2>
      <ChatRow v-for="entry in inbox.pinned" :key="entry.key" :thread="entry.thread" :current="entry.thread.id === open" />
      <h2 v-if="inbox.pinned.length && inbox.recent.length" class="pane-group inbox-heading">{{ t("Recent") }}</h2>
      <template v-for="entry in inbox.recent" :key="entry.key">
        <ChatRow v-if="entry.kind === 'role'" :thread="entry.thread" :current="entry.thread.id === open" />
        <GroupRow v-else :group="entry.group" :current="groupArg(entry.group.name) === open" />
      </template>
      <template v-if="inbox.archived.length">
        <button class="pane-group pane-toggle" type="button" :aria-expanded="showArchived" @click="showArchived = !showArchived">
          <Icon name="archive" size="xs" />{{ t("Archived") }} · {{ inbox.archived.length }}
          <Icon class="pane-chevron" :class="{ open: showArchived }" name="chevron" size="xs" />
        </button>
        <template v-if="showArchived">
          <ChatRow v-for="entry in inbox.archived" :key="entry.key" :thread="entry.thread" :current="entry.thread.id === open" />
        </template>
      </template>
    </template>
  </div>
</template>

<style>
.inbox-heading { margin: 0; }
.inbox-actions, .inbox-filters { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 12px 8px; }
.inbox-actions .btn { flex: 1; padding-inline: 10px; text-decoration: none; }
.inbox-filters button { padding: 0 12px; min-height: 36px; border-radius: 18px; color: var(--muted); font-size: 0.9rem; }
.inbox-filters button:hover { background: var(--hover); }
.inbox-filters button[aria-pressed="true"] { background: var(--accent-soft); color: var(--accent); font-weight: 650; }
.pull-indicator { flex: none; display: flex; align-items: center; justify-content: center; overflow: hidden; color: var(--muted); }
.pane-list:not(.pulling) .pull-indicator { transition: height 0.18s ease; }
.pull-indicator svg { transform: rotate(90deg); transition: transform 0.15s ease, color 0.15s ease; }
.pull-indicator svg.ready { color: var(--accent); transform: rotate(-90deg); }
.pane-list { overscroll-behavior-y: contain; }
.pane-toggle { display: flex; align-items: center; gap: 6px; width: 100%; text-align: left; color: var(--muted); }
.pane-toggle .pane-chevron { margin-left: auto; transition: transform 0.18s ease; }
.pane-toggle .pane-chevron.open { transform: rotate(90deg); }
</style>
