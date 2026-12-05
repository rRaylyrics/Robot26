<script setup lang="ts">
import { t as tr } from '../i18n';
defineProps<{ title: string; description: string }>();
</script>

<template>
  <div class="diagnostic-empty" role="status">
    <svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
      <rect x="5" y="4" width="22" height="24" rx="4" />
      <path d="M11 11h10M11 16h10M11 21h5" stroke-linecap="round" />
    </svg>
    <h4>{{ tr(title) }}</h4>
    <p>{{ tr(description) }}</p>
  </div>
</template>

<style scoped>
.diagnostic-empty { flex: 1; min-height: 180px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; padding: 36px 24px; box-sizing: border-box; text-align: center; }
svg { width: 32px; height: 32px; margin-bottom: 4px; color: var(--xr-text-placeholder); }
h4 { margin: 0; font-size: 14px; font-weight: 500; color: var(--xr-text); }
p { max-width: 42ch; margin: 0; font-size: 12px; line-height: 1.8; color: var(--xr-muted); }
</style>
