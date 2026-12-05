<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import type { CerebellumClient } from '../api';
import { t as tr } from '../i18n';
import styles from '../gettingStarted.css?inline';

const props = defineProps<{
  client: CerebellumClient; modelId?: string; deviceId: string; deviceOnline: boolean;
  vlaId?: string; vlaCompatible?: boolean; manualExecution?: boolean;
  activeTaskId?: string | null; replayTaskId?: string | null;
}>();
export type GettingStartedAction = 'device' | 'model' | 'vla' | 'scene' | 'plan' | 'task' | 'review';
const emit = defineEmits<{ action: [id: GettingStartedAction] }>();
const storageKey = 'xr.getting-started.v1';
type Progress = { collapsed: boolean; scene: string[]; plan: string[]; started: boolean; reviewed: boolean };
function loadProgress(): Progress {
  const fallback: Progress = { collapsed: false, scene: [], plan: [], started: false, reviewed: false };
  try {
    const value = JSON.parse(localStorage.getItem(storageKey) ?? 'null');
    if (!value || typeof value !== 'object') return fallback;
    return { collapsed: value.collapsed === true, started: value.started === true, reviewed: value.reviewed === true,
      scene: Array.isArray(value.scene) ? value.scene.filter((id: unknown) => typeof id === 'string') : [],
      plan: Array.isArray(value.plan) ? value.plan.filter((id: unknown) => typeof id === 'string') : [] };
  } catch { return fallback; }
}
const progress = ref(loadProgress());
watch(progress, value => {
  try { localStorage.setItem(storageKey, JSON.stringify(value)); } catch { /* Session-only progress remains usable. */ }
}, { deep: true });
const expanded = ref<GettingStartedAction | null>(null);
const hasHistory = ref(false);
const loading = ref(false);
const loadError = ref(false);
let request = 0;
async function refresh(): Promise<void> {
  const current = ++request;
  loading.value = true;
  try {
    const history = await props.client.tasks();
    if (current !== request) return;
    hasHistory.value = history.tasks.length > 0;
    loadError.value = false;
  } catch (error) {
    if (current !== request) return;
    hasHistory.value = false;
    loadError.value = true;
  }
  loading.value = false;
}
onMounted(refresh);
onBeforeUnmount(() => { request++; });
function activate(id: GettingStartedAction): void { emit('action', id); }
watch(() => props.activeTaskId, id => { if (id) progress.value.started = true; }, { immediate: true });
watch(() => props.replayTaskId, id => { if (id) progress.value.reviewed = true; }, { immediate: true });
const confirmed = (id: 'scene' | 'plan') => !!props.deviceId && progress.value[id].includes(props.deviceId);
const steps = computed(() => [
  { id: 'device' as const, title: tr('接入真机或仿真'), detail: tr('复制接入 Prompt，让 AI 准备 RAP 服务，再将地址添加到 XR Harness。'), action: tr('添加设备'), done: !!props.deviceId && props.deviceOnline, state: tr('已连接') },
  { id: 'model' as const, title: tr('配置 Agent 模型'), detail: tr('选择支持图像输入的模型。Watcher 和 Monitor 可沿用默认模型。'), action: tr('设置模型'), done: !!props.modelId, state: tr('已选择') },
  { id: 'vla' as const, title: tr('配置 VLA 动作模型'), detail: tr('Agent 模型负责理解与规划，VLA 负责生成机器人动作。在 Action 方案中选择或添加模型服务，并测试连接；人工遥操无需配置 VLA。'), action: tr('配置 VLA'), done: !!props.manualExecution || (!!props.vlaId && props.vlaCompatible === true), state: props.manualExecution ? tr('人工模式可跳过') : tr('已选择') },
  { id: 'scene' as const, title: tr('确认现场画面'), detail: tr('查看当前设备的实时画面与状态，确认图像正常后再继续。'), action: tr('查看现场'), done: confirmed('scene'), state: tr('已确认') },
  { id: 'plan' as const, title: tr('确认执行方案'), detail: tr('选择模型执行或人工遥操，以及任务判定方式。模型执行需要兼容的动作模型。'), action: tr('设置执行方案'), done: confirmed('plan'), state: tr('已确认') },
  { id: 'task' as const, title: tr('发起第一个任务'), detail: tr('在对话框描述一个简单、具体的目标，确认指令和权限后开始执行。'), action: tr('填写任务'), done: progress.value.started || hasHistory.value, state: tr('已有任务记录') },
  { id: 'review' as const, title: tr('回看一次执行结果'), detail: tr('从记录中打开一次任务，查看结束原因、步骤和判定；有录像时可回放。'), action: tr('查看记录'), done: progress.value.reviewed, state: tr('已查看') },
]);
const completed = computed(() => steps.value.filter(step => step.done).length);
function confirm(id: 'scene' | 'plan'): void {
  if (!props.deviceId || !props.deviceOnline) return;
  if (!progress.value[id].includes(props.deviceId)) progress.value[id].push(props.deviceId);
}
</script>

<template>
  <section class="xr-getting-started" :aria-label="tr('开始使用 XR Harness')" @click.stop>
    <component :is="'style'">{{ styles }}</component>
    <button type="button" class="xr-gs-heading" :aria-label="tr(progress.collapsed ? '展开指引' : '收起指引')" :aria-expanded="!progress.collapsed" @click="progress.collapsed = !progress.collapsed">
      <span class="xr-gs-heading-label">{{ tr('入门指引') }}</span>
      <span class="xr-gs-count">{{ completed }}/{{ steps.length }}</span>
      <svg class="xr-gs-chevron" viewBox="0 0 16 16" aria-hidden="true"><path d="m4.5 6.5 3.5 3.5 3.5-3.5" /></svg>
    </button>
    <template v-if="!progress.collapsed">
      <div class="xr-gs-progress" role="progressbar" :aria-label="tr('入门进度')" :aria-valuemin="0" :aria-valuemax="steps.length" :aria-valuenow="completed"><span :style="{ width: `${completed / steps.length * 100}%` }" /></div>
      <div class="xr-gs-body">
        <p v-if="loading || loadError" class="xr-gs-notice" role="status">{{ loading ? tr('正在读取配置…') : tr('部分状态暂时无法读取') }} <button v-if="loadError && !loading" type="button" @click="refresh">{{ tr('重试') }}</button></p>
        <ol class="xr-gs-steps">
          <li v-for="step in steps" :key="step.id">
            <button type="button" class="xr-gs-row" :title="step.done ? step.state : undefined" :aria-expanded="expanded === step.id" @click="expanded = expanded === step.id ? null : step.id">
              <span class="xr-gs-check" :class="{ done: step.done }" aria-hidden="true">{{ step.done ? '✓' : '' }}</span>
              <span class="xr-gs-label">{{ step.title }}</span><span v-if="step.done" class="xr-gs-state">{{ step.state }}</span>
              <svg class="xr-gs-chevron" viewBox="0 0 16 16" aria-hidden="true"><path d="m4.5 6.5 3.5 3.5 3.5-3.5" /></svg>
            </button>
            <div v-if="expanded === step.id" class="xr-gs-detail">
              <p>{{ step.detail }}</p>
              <div class="xr-gs-actions"><button type="button" @click="activate(step.id)">{{ step.action }}</button>
                <button v-if="(step.id === 'scene' || step.id === 'plan') && !step.done" type="button" class="xr-gs-confirm" :disabled="!deviceId || !deviceOnline" @click="confirm(step.id)">{{ tr('我已确认') }}</button>
              </div>
            </div>
          </li>
        </ol>
      </div>
    </template>
  </section>
</template>
