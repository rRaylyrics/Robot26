<script setup lang="ts">
import { t as tr } from '../i18n';
import type { VlaCompatibility } from '../api';
defineProps<{ matches: VlaCompatibility[]; empty: boolean }>();
const names: Record<string,string> = {follow_trajectory:'末端轨迹',move_eef:'末端位姿',move_joints:'关节位置',joint_command:'关节命令',joint_velocity:'关节速度',joint_effort:'关节力矩'};
</script>

<template>
  <details v-if="matches.length" :open="empty" class="vla-negotiation">
    <summary>{{ tr('模型与 RAP 能力协商') }}</summary>
    <div v-for="match in matches" :key="match.backend_id" class="negotiation-row">
      <strong>{{ match.label }}</strong> · {{ match.compatible ? (match.status === 'converted' ? tr('标准转换') : tr('直接执行')) : tr('暂不可执行') }}
      <div>{{ match.summary }}</div>
      <div v-if="match.model.input?.views?.length">{{ tr('模型输入视角：') }}{{ match.model.input.views.join('、') }}</div>
      <div v-if="match.model.output?.dimensions">{{ tr('模型输出：') }}{{ match.model.output.arms }} {{ tr('臂 ·') }} {{ match.model.output.dimensions }} {{ tr('维 ·') }} {{ match.model.output.space === 'joint_position' ? tr('关节位置') : tr('末端位姿') }} · {{ match.model.input?.pose_reference }}</div>
      <div v-if="match.machine.drive_modes.length">{{ tr('设备驱动：') }}{{ [...new Set(match.machine.drive_modes.map(mode => names[mode.capability] || mode.capability))].join('、') }}</div>
      <div v-for="conversion in match.conversions" :key="conversion.code">{{ conversion.description }}</div>
    </div>
    <div class="negotiation-note">{{ tr('以上是声明协商结果；模型连通、动作执行和任务效果分别验证。') }}</div>
  </details>
</template>

<style scoped>
.vla-negotiation {margin:8px 0;font-size:12px;color:var(--xr-info);line-height:1.6}
.negotiation-row {padding:8px 0;border-bottom:1px solid var(--xr-line-soft);overflow-wrap:anywhere}
.negotiation-note {margin-top:6px;color:var(--xr-text-3)}
</style>
