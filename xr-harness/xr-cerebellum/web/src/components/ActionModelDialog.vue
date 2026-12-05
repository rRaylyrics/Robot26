<script setup lang="ts">
import PlatformDialog from './PlatformDialog.vue';
defineProps<{ title: string; wide?: boolean }>();
const emit = defineEmits<{ close: [] }>();
</script>

<template>
  <PlatformDialog dialog-class="action-model-dialog" :title="title" :wide="wide" eyebrow="ACTION MODELS" hide-close-tooltip @close="emit('close')">
    <slot />
    <template v-if="$slots.footer" #footer><slot name="footer" /></template>
  </PlatformDialog>
</template>
