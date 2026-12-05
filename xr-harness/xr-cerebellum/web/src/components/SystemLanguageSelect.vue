<script setup lang="ts">
import type { CerebellumClient } from '../api';
import { currentLocale, SUPPORTED_LOCALES, t as tr } from '../i18n';
import { systemLanguage } from '../systemLanguage';

const props = defineProps<{ client: CerebellumClient; compact?: boolean; id: string }>();
const { saving, saveError } = systemLanguage;
async function choose(event: Event): Promise<void> {
  const select = event.target as HTMLSelectElement;
  await systemLanguage.select(props.client, select.value);
  select.value = currentLocale.value;
}
</script>

<template>
  <div class="system-language" :class="{ compact }">
    <label v-if="!compact" class="language-label" :for="id">{{ tr('系统语言') }}</label>
    <select :id="id" :aria-label="tr('系统语言')" :title="tr('系统语言')"
      :value="currentLocale" :disabled="saving" :aria-busy="saving"
      :aria-describedby="saveError ? `${id}-error` : undefined" @change="choose">
      <option v-for="language in SUPPORTED_LOCALES" :key="language.value" :value="language.value">
        {{ language.label }}
      </option>
    </select>
    <p v-if="!compact" class="desc">{{ tr('统一切换 Agent、调试、执行和设置界面，新任务的判定与观察汇报也使用所选语言。') }}</p>
    <p v-if="saveError" :id="`${id}-error`" class="language-error" role="alert">
      {{ tr('系统语言保存失败，请重试。当前语言保持不变。') }}
    </p>
  </div>
</template>

<style scoped>
.system-language { position: relative; }
.system-language:not(.compact) { display: grid; grid-template-columns: minmax(0, 1fr) 240px; gap: 4px 28px; align-items: center; padding: 18px 0; }
.system-language:not(.compact) .language-label { margin: 0; font-size: 13px; }
.system-language:not(.compact) select { grid-column: 2; grid-row: 1 / 3; width: 100%; background: var(--xr-surface-2); border-color: transparent; }
.system-language:not(.compact) .desc { margin: 0; grid-column: 1; }
.system-language:not(.compact) .language-error { grid-column: 1 / -1; }
@media (max-width: 700px) { .system-language:not(.compact) { grid-template-columns: minmax(0, 1fr); gap: 8px; } .system-language:not(.compact) select { grid-column: 1; grid-row: 3; width: min(100%, 280px); } }
.language-label { display: block; font-weight: 500; margin-bottom: 8px; }
select { width: min(100%, 280px); padding: 8px 10px; border: 1px solid var(--xr-line-strong); border-radius: 6px; background: var(--xr-control-bg); color: var(--xr-text-strong); font: inherit; }
select:focus-visible { outline: 2px solid var(--xr-accent, #7360c5); outline-offset: 2px; }
select:disabled { cursor: wait; opacity: .6; }
.desc { margin: 8px 0 0; color: var(--xr-text-soft); font-size: 12px; line-height: 1.6; }
.language-error { margin: 8px 0 0; color: var(--xr-danger); font-size: 12px; line-height: 1.6; }
.compact { flex: none; }
.compact select { width: auto; max-width: 116px; padding: 6px 8px; font-size: 12px; }
.compact .language-error { position: absolute; z-index: 50; inset-inline-end: 0; top: 100%; width: 240px; padding: 10px 12px; background: var(--xr-surface); border: 1px solid var(--xr-line-strong); border-radius: 6px; box-shadow: 0 4px 16px #251c3514; }
</style>
