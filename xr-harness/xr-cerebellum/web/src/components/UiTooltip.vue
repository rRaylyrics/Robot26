<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue';
const props = defineProps<{ label: string; disabled?: boolean; parentTrigger?: boolean }>();
const id = useId();
const anchor = ref<HTMLElement | null>(null);
const bubble = ref<HTMLElement | null>(null);
const open = ref(false);
const destination = ref<string | HTMLElement>('body');
const position = ref({ left: '0px', top: '0px' });
let timer: ReturnType<typeof setTimeout> | undefined;
async function show() {
  if (props.disabled) return;
  destination.value = anchor.value?.ownerDocument === document ? anchor.value.closest('dialog') ?? 'body' : 'body';
  open.value = true;
  await nextTick();
  if (!open.value || !anchor.value || !bubble.value) return;
  const target = props.parentTrigger ? anchor.value.parentElement ?? anchor.value : anchor.value;
  const a = target.getBoundingClientRect();
  let left = a.left, top = a.top;
  let owner = target.ownerDocument;
  // Operator controls can live in the same-origin Brain frame while the
  // tooltip stays in the platform document, where its styles are installed.
  while (owner !== document) {
    const frame = owner.defaultView?.frameElement as HTMLElement | null;
    if (!frame) break;
    const box = frame.getBoundingClientRect();
    left += box.left + frame.clientLeft;
    top += box.top + frame.clientTop;
    owner = frame.ownerDocument;
  }
  const b = bubble.value.getBoundingClientRect();
  position.value = {
    left: `${Math.max(8, Math.min(left + a.width / 2 - b.width / 2, window.innerWidth - b.width - 8))}px`,
    top: `${top + a.height + b.height + 16 < window.innerHeight ? top + a.height + 8 : Math.max(8, top - b.height - 8)}px`,
  };
}
function enter() { clearTimeout(timer); timer = setTimeout(show, 300); }
function hide() { clearTimeout(timer); open.value = false; }
watch(() => props.disabled, disabled => { if (disabled) hide(); });
function keydown(event: KeyboardEvent) { if (event.key === 'Escape') hide(); }
let parent: HTMLElement | null = null;
onMounted(() => {
  if (!props.parentTrigger) return;
  parent = anchor.value?.parentElement ?? null;
  parent?.addEventListener('focus', show);
  parent?.addEventListener('blur', hide);
  parent?.addEventListener('keydown', keydown);
  parent?.addEventListener('pointerdown', hide);
  parent?.addEventListener('pointerleave', hide);
  parent?.addEventListener('pointerenter', enter);
});
onBeforeUnmount(() => {
  hide();
  parent?.removeEventListener('focus', show);
  parent?.removeEventListener('blur', hide);
  parent?.removeEventListener('keydown', keydown);
  parent?.removeEventListener('pointerdown', hide);
  parent?.removeEventListener('pointerleave', hide);
  parent?.removeEventListener('pointerenter', enter);
});
</script>
<template>
  <span ref="anchor" class="ui-tooltip-anchor" :class="{ 'parent-trigger': parentTrigger }" :aria-describedby="open ? id : undefined"
    @pointerenter="enter" @pointerleave="hide" @focusin="show" @focusout="hide" @keydown.esc="hide" @pointerdown="hide">
    <slot />
    <Teleport :to="destination"><span v-if="open" :id="id" ref="bubble" role="tooltip" class="ui-tooltip" :style="position">{{ label }}</span></Teleport>
  </span>
</template>
<style scoped>
.ui-tooltip-anchor { display: inline-flex; align-items: center; min-width: 0; }
.ui-tooltip-anchor.parent-trigger { display: contents; }
.ui-tooltip { position: fixed; z-index: 2100; max-width: min(280px, calc(100vw - 32px)); padding: 7px 10px; border-radius: 7px; background: var(--xr-text-strong); color: var(--xr-surface); font-size: 12px; line-height: 1.5; pointer-events: none; box-shadow: var(--xr-menu-shadow); }
</style>
