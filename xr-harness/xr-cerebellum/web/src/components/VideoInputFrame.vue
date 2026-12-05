<script setup lang="ts">
import { t as tr } from '../i18n';
import { onMounted, onBeforeUnmount, ref, watch } from 'vue';
const props = defineProps<{ url: string; seconds: number }>();
const player = ref<HTMLVideoElement>();
const visible = ref(false);
const failed = ref(false);
let observer: IntersectionObserver | undefined;
function seek() { if (player.value && Number.isFinite(player.value.duration)) player.value.currentTime = Math.min(props.seconds, player.value.duration); }
watch(() => props.seconds, seek);
onMounted(() => { observer = new IntersectionObserver(rows => { if (rows.some(row => row.isIntersecting)) { visible.value = true; observer?.disconnect(); } }); if (player.value) observer.observe(player.value); });
onBeforeUnmount(() => observer?.disconnect());
</script>
<template><video v-show="!failed" ref="player" :src="visible ? url : undefined" muted playsinline preload="metadata" @loadedmetadata="seek" @error="failed = true" /><span v-if="failed">{{ tr('录像帧不可用') }}</span></template>
<style scoped>video { width:100%; aspect-ratio:16/9; background: var(--xr-surface-3); border-radius:4px; }</style>
