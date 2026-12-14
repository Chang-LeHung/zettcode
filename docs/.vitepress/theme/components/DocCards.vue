<script setup lang="ts">
import { withBase } from "vitepress";

export interface DocCardItem {
  title: string;
  description: string;
  link: string;
  badge?: string;
}

withDefaults(
  defineProps<{
    items: DocCardItem[];
    columns?: 2 | 3;
  }>(),
  { columns: 2 },
);
</script>

<template>
  <div class="zc-cards" :class="`zc-cards-${columns}`">
    <a v-for="item in items" :key="item.link" class="zc-card" :href="withBase(item.link)">
      <div class="zc-card-head">
        <span class="zc-card-title">{{ item.title }}</span>
        <span v-if="item.badge" class="zc-card-badge">{{ item.badge }}</span>
      </div>
      <p class="zc-card-desc">{{ item.description }}</p>
      <span class="zc-card-arrow" aria-hidden="true">→</span>
    </a>
  </div>
</template>
