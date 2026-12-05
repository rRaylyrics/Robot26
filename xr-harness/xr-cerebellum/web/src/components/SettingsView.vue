<script setup lang="ts">
import { t as tr } from '../i18n';
import { computed, onMounted, ref } from 'vue';
import type {
  CerebellumClient,
  PlatformSettingsGroup,
  PlatformSettingsLayout,
} from '../api';
import { acceptsNotification, notificationPreferences, notificationSources, setNotificationPreference } from '../notificationPreferences';
import { platformThemePreference, platformThemes, setPlatformTheme } from '../platformTheme';
import SystemLanguageSelect from './SystemLanguageSelect.vue';

const props = defineProps<{
  client: CerebellumClient;
  active?: boolean;
}>();

const selectedTheme = computed({ get: () => platformThemePreference.value, set: setPlatformTheme });

const settingGroups = computed(() => (psLayout.value?.groups ?? []).map(group => ({
  ...group, fields: group.fields.filter(field => field.key !== 'notify_mcp'),
})).filter(group => group.fields.length));
const channels = computed(() => [
  { key: 'bubbles' as const, label: '气泡提示', on: notificationPreferences.value.bubbles },
  { key: 'badge' as const, label: '铃铛未读红点', on: notificationPreferences.value.badge },
]);
const sources = Object.entries(notificationSources) as [keyof typeof notificationSources, string][];
const shuttingDown = ref(false);
const resetting = ref(false);
const note = ref<{ ok: boolean; text: string } | null>(null);

// 「System 0 设备自检」块 2026-10-27 下线（用户定调）：它测的链路/状态流/观测
// 现在在「System 0 执行层」面板里有更细的入口（每台机的「详情」弹窗给状态订阅
// 逐流与「读取一次」、主从下拉自带能力匹配缺项、刷新平台接口会重取 Describe，
// 出问题时机器人状态卡与三路画面直接可见），这里再放一个粗粒度自检只是冗余。
// 服务端 POST /system0/selftest 保留（Agent 走 platform_control domain=system0
// operation=selftest 的脚本化诊断要用），只是不再在设置页开按钮。

// 现在只由 param_registry.PLATFORM_SETTINGS_PANELS 那一块承载，且带 api_key。

// 「画面轨迹标定」+「手眼自动标定」块 2026-10-27 整块下线（用户定调）：
//   * 轨迹标定本质是**具体机型自己**的功能（手眼 4×4 是「这台机的 face 相机 ↔
//     这台机的基座」的几何关系，换机就失效），不是平台能力；
//   * 而且现在**根本没有可用的实现**：当前 System0 profile 对外声明的
//     `hand_eye_available: False`，RAP 能力清单里也没有手眼标定能力，点
//     「开始自动标定」直接 409「当前 System0 不支持手眼标定」；
//   * 用户定调：先删掉，未来按机型重做（届时入口应放在「这台机」的详情里，
//     与抓夹零点校准同一处，而不是平台设置）。
// 回放页那个「✦ 轨迹」开关的消费侧（ReplayView 的 trajectory_overlay 读取）保留：
// 未来标定重做后它能直接复用，现在因为读不到标定值，开关本身就是禁用态。

// ---- 平台级设置块（2026-10-27）：回看缓存 / 判定模型 / 基座模型。
// 这三组键从来不进 /run 表单（它们改的是平台容量与底座端点，不是「这次任务
// 怎么跑」），此前只活在注册表 + /settings 里、页面无入口——用户当场问「回看
// 缓存窗口在哪里配」。分组与取值带由 GET /platform-settings 下发（服务端
// param_registry.PLATFORM_SETTINGS_PANELS 是单一声明源），页面只渲染。
const psLayout = ref<PlatformSettingsLayout | null>(null);
const psValues = ref<Record<string, string>>({});
/** 服务端回执里的密钥状态（只回 set + 尾号，永不回明文）。 */
const psSecretSet = ref<Record<string, boolean>>({});
const psSecretTail = ref<Record<string, string | null>>({});
const psSaving = ref(false);
const psNote = ref<{ ok: boolean; text: string } | null>(null);

function psFieldValue(key: string): string {
  return psValues.value[key] ?? '';
}

function setPsField(key: string, value: string): void {
  psValues.value = { ...psValues.value, [key]: value };
}

/** choice 控件的候选 → 中文标签（未登记的候选直接显示原值）。 */
const CHOICE_LABELS: Record<string, string> = {
  follow: '跟随平台',
  light: '亮色',
  dark: '暗色',
};

/** 布尔控件（toggle）：服务端只给 control='toggle'，页面渲染成开关。 */
function psToggleOn(key: string): boolean {
  return psValues.value[key] === 'true';
}

function setPsToggle(key: string, on: boolean): void {
  setPsField(key, on ? 'true' : 'false');
}

/** 单向开关：点一下立刻保存（开关类不需要「保存这一组」这一步）。 */
async function togglePlatformSetting(key: string, on: boolean): Promise<void> {
  setPsToggle(key, on);
  if (psSaving.value) return;
  psSaving.value = true;
  psNote.value = null;
  try {
    const resp = await props.client.saveSettings({ [key]: on } as never);
    if (!resp.ok) {
      setPsToggle(key, !on);
      psNote.value = { ok: false, text: tr('保存失败：服务端未接受') };
      return;
    }
    hydratePlatformPs((resp.settings ?? {}) as Record<string, unknown>);
    psNote.value = {
      ok: true,
      text: on
        ? tr('已开启：Agent/MCP 改了平台设置，本机表单会立刻跟着变并提示。')
        : tr('已关闭：本机草稿优先——平台改动只提示，不动你正在填的内容。'),
    };
  } catch (err) {
    setPsToggle(key, !on);
    psNote.value = { ok: false, text: tr('保存失败: {0}', { '0': errMsg(err) }) };
  } finally {
    psSaving.value = false;
  }
}

async function savePlatformSettings(group: PlatformSettingsGroup): Promise<void> {
  if (psSaving.value) return;
  psSaving.value = true;
  psNote.value = null;
  try {
    const patch: Record<string, unknown> = {};
    for (const field of group.fields) {
      const raw = psFieldValue(field.key).trim();
      if (field.control === 'password') {
        // 空 = 不动（密钥永不回填明文，留空不能等于「清掉」）。
        if (raw) patch[field.key] = raw;
        continue;
      }
      if (!raw) continue;
      if (field.control === 'toggle') {
        patch[field.key] = raw === 'true';
      } else if (field.control === 'number') {
        const parsed = Number(raw);
        if (!Number.isFinite(parsed)) {
          psNote.value = { ok: false, text: tr('{0} 不是数字', { '0': tr(field.label) }) };
          return;
        }
        patch[field.key] = parsed;
      } else {
        patch[field.key] = raw;
      }
    }
    if (!Object.keys(patch).length) {
      psNote.value = { ok: false, text: tr('没有要保存的值') };
      return;
    }
    const resp = await props.client.saveSettings(patch as never);
    if (!resp.ok) {
      psNote.value = { ok: false, text: tr('保存失败：服务端未接受（取值超出允许范围？）') };
      return;
    }
    hydratePlatformPs((resp.settings ?? {}) as Record<string, unknown>);
    psNote.value = { ok: true, text: tr('已保存为平台默认。') };
  } catch (err) {
    psNote.value = { ok: false, text: tr('保存失败: {0}', { '0': errMsg(err) }) };
  } finally {
    psSaving.value = false;
  }
}

/** /settings 回灌：数值/文本直接落表单，密钥只落「已存 / 尾号」状态。 */
function hydratePlatformPs(saved: Record<string, unknown>): void {
  const next = { ...psValues.value };
  for (const group of psLayout.value?.groups ?? []) {
    for (const field of group.fields) {
      const value = saved[field.key];
      if (field.control === 'password') {
        const setKey = `${field.key}_set`;
        const tailKey = `${field.key}_tail`;
        if (typeof saved[setKey] === 'boolean') {
          psSecretSet.value = { ...psSecretSet.value, [field.key]: saved[setKey] as boolean };
        }
        if (setKey in saved) {
          psSecretTail.value = {
            ...psSecretTail.value,
            [field.key]: (saved[tailKey] as string | null) ?? null,
          };
        }
        continue;
      }
      // 没存过的键 → 用注册表默认值（GET /settings 只回存过的键；新键首次上线
      // 时没人存过，若只认 /settings 会把布尔开关画成「关」而平台实际按默认跑）。
      const effective = (value != null && value !== '') ? value : field.default;
      if (typeof effective === 'boolean') next[field.key] = effective ? 'true' : 'false';
      else if (effective != null && effective !== '') next[field.key] = String(effective);
    }
  }
  psValues.value = next;
}

async function loadPlatformPs(): Promise<void> {
  if (!psLayout.value) psLayout.value = await props.client.platformSettingsLayout();
  if (!psLayout.value) return;
  try {
    const payload = await props.client.settings();
    hydratePlatformPs((payload.settings ?? {}) as Record<string, unknown>);
  } catch {
    // 拉取失败保留空值——保存仍是服务端权威覆盖写。
  }
}

onMounted(() => {
  // 只剩平台级设置块（回看缓存 / 控制台行为）——它们自己拉 /settings。
  void loadPlatformPs();
});

function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

async function shutdownService() {
  if (shuttingDown.value) return;
  if (!window.confirm(
    tr('退出小脑进程？') + '\n\n' +
    tr('小脑会先请求软停止（SafeStop）。进程退出时页面会断开，XR Harness 托管的实例会自动重启。'),
  )) return;
  shuttingDown.value = true;
  try {
    const resp = await props.client.shutdown('web console shutdown');
    note.value = resp.ok
      ? { ok: true, text: tr('小脑正在退出，页面即将断开。') }
      : { ok: false, text: tr('关闭失败: {0}', { '0': resp.error ?? tr('未知') }) };
  } catch (err) {
    note.value = { ok: false, text: tr('请求失败（服务可能已关闭）: {0}', { '0': errMsg(err) }) };
  } finally {
    shuttingDown.value = false;
  }
}

async function resetPlatform() {
  if (resetting.value || shuttingDown.value) return;
  if (!window.confirm(
    tr('恢复平台默认设置？\n\n将清除服务端已保存的平台配置，运行参数回到部署环境默认值。\n任务卡片、本地卡片库与采集数据不会删除。'),
  )) return;
  resetting.value = true;
  try {
    const resp = await props.client.resetSettings();
    if (!resp.ok) {
      note.value = { ok: false, text: tr('重置失败：服务端未接受请求。') };
      return;
    }
    // Reset the browser draft as well, otherwise a reload would immediately
    // hydrate the just-cleared server defaults from the previous form values.
    localStorage.removeItem('xr-cerebellum-web:run-form');
    localStorage.removeItem('xr-cerebellum-web:run-form-meta');
    note.value = { ok: true, text: tr('平台默认已重置，页面即将刷新。任务卡片与采集数据未受影响。') };
    window.setTimeout(() => window.location.reload(), 700);
  } catch (err) {
    note.value = { ok: false, text: tr('重置失败: {0}', { '0': errMsg(err) }) };
  } finally {
    resetting.value = false;
  }
}
</script>

<template>
  <section class="settings">
    <section class="settings-group">
      <SystemLanguageSelect id="platform-language" :client="client" />
      <div class="ps-row appearance-row">
        <div class="ps-copy">
          <label for="platform-theme">{{ tr('平台主题') }}</label>
          <p>{{ tr('应用到平台界面和内嵌 Agent，偏好保存在当前浏览器。') }}</p>
        </div>
        <select id="platform-theme" v-model="selectedTheme">
          <option v-for="(label, value) in platformThemes" :key="value" :value="value">{{ tr(label) }}</option>
        </select>
      </div>
    </section>
    <section class="platform-group" aria-labelledby="notification-settings-title">
      <h3 id="notification-settings-title">{{ tr('消息通知') }}</h3>
      <div class="settings-group">
        <div v-for="channel in channels" :key="channel.key" class="ps-row">
          <span class="ps-copy">{{ tr(channel.label) }}</span>
          <button type="button" class="ps-switch" role="switch" :aria-label="tr(channel.label)"
            :aria-checked="channel.on" :class="{ on: channel.on }"
            @click="setNotificationPreference(channel.key, !channel.on)"><span /></button>
        </div>
      </div>
      <h4 class="notification-source-title">{{ tr('接收的消息类型') }}</h4>
      <div class="settings-group">
        <div v-for="[key, label] in sources" :key="key" class="ps-row">
          <span class="ps-copy">{{ tr(label) }}</span>
          <button type="button" class="ps-switch" role="switch" :aria-label="tr(label)"
            :aria-checked="acceptsNotification(key)" :class="{ on: acceptsNotification(key) }"
            @click="setNotificationPreference(key, !acceptsNotification(key))"><span /></button>
        </div>
      </div>
    </section>
    <section v-for="group in settingGroups" :key="group.id" class="platform-group">
      <h3>{{ tr(group.label) }}</h3>
      <div class="settings-group">
        <div v-for="field in group.fields" :key="field.key" class="ps-row">
          <div class="ps-copy">
            <label :for="`ps-${field.key}`">{{ tr(field.label) }}<span v-if="field.unit" class="ps-unit"> · {{ tr(field.unit) }}</span></label>
            <p v-if="field.note">{{ tr(field.note) }}</p>
            <small v-if="field.secret && psSecretSet[field.key]">{{ tr('已存') }} {{ psSecretTail[field.key] || '' }}</small>
          </div>
          <button v-if="field.control === 'toggle'" :id="`ps-${field.key}`" type="button" class="ps-switch" role="switch"
            :aria-label="tr(field.label)" :aria-checked="psToggleOn(field.key)" :class="{ on: psToggleOn(field.key) }" :disabled="psSaving"
            @click="togglePlatformSetting(field.key, !psToggleOn(field.key))"><span /></button>
          <select v-else-if="field.control === 'choice'" :id="`ps-${field.key}`" :value="psFieldValue(field.key)" :disabled="psSaving" @change="setPsField(field.key, ($event.target as HTMLSelectElement).value)">
            <option v-for="option in field.options ?? []" :key="option" :value="option">{{ tr(CHOICE_LABELS[option] ?? option) }}</option>
          </select>
          <input v-else-if="field.control === 'number'" :id="`ps-${field.key}`" type="number" :min="field.min ?? undefined" :max="field.max ?? undefined" :step="field.step ?? 'any'"
            :value="psFieldValue(field.key)" :disabled="psSaving" @input="setPsField(field.key, ($event.target as HTMLInputElement).value)" />
          <input v-else-if="field.control === 'password'" :id="`ps-${field.key}`" type="password" :value="psFieldValue(field.key)"
            :placeholder="psSecretSet[field.key] ? tr('已保存（留空 = 不改）') : tr('填入密钥')" autocomplete="off" :disabled="psSaving" @input="setPsField(field.key, ($event.target as HTMLInputElement).value)" />
          <input v-else :id="`ps-${field.key}`" type="text" :value="psFieldValue(field.key)" spellcheck="false" :disabled="psSaving" @input="setPsField(field.key, ($event.target as HTMLInputElement).value)" />
        </div>
        <div v-if="group.fields.some(field => field.control !== 'toggle')" class="group-actions">
          <button class="save-btn" :disabled="psSaving" @click="savePlatformSettings(group)">{{ psSaving ? tr('保存中…') : tr('保存这一组') }}</button>
        </div>
      </div>
    </section>
    <p v-if="psNote" class="inline-note" :class="psNote.ok ? 'ok' : 'err'" role="status">{{ psNote.text }}</p>
    <details class="maintenance-settings">
      <summary>{{ tr('维护与重置') }}</summary>
      <div class="settings-group">
        <div class="ps-row">
          <div class="ps-copy">
            <span>{{ tr('恢复默认') }}</span>
            <p>{{ tr('重置平台配置，保留任务卡片与采集数据。') }}</p>
          </div>
          <button class="reset-btn" :disabled="resetting || shuttingDown" @click="resetPlatform">
            {{ resetting ? tr('重置中…') : tr('恢复默认') }}
          </button>
        </div>
        <div class="ps-row">
          <div class="ps-copy">
            <span>{{ tr('小脑进程') }}</span>
            <p>{{ tr('如需停止 XR Harness 核心服务，请在部署主机运行 ./xr-harness stop 并指定站点配置，或停止对应的 systemd 用户服务。') }}</p>
          </div>
          <button class="shutdown-btn" :disabled="shuttingDown || resetting" @click="shutdownService">
            {{ shuttingDown ? tr('正在退出…') : tr('退出小脑进程') }}
          </button>
        </div>
      </div>
      <p v-if="note" class="inline-note" :class="note.ok ? 'ok' : 'err'" role="status">{{ note.text }}</p>
    </details>
  </section>
</template>

<style scoped>
.settings { min-width: 0; color: var(--xr-text); }
.settings-group { border: 1px solid var(--xr-line-soft); border-radius: 14px; padding: 0 20px; background: var(--xr-surface); }
.platform-group { margin-top: 32px; }
.notification-source-title { margin: 16px 0 8px; font-size: 12px; color: var(--xr-text-2); font-weight: 600; }
h3 { margin: 0 0 12px; font-size: 14px; font-weight: 500; color: var(--xr-text-strong); }
.ps-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(150px, 38%); align-items: center; gap: 24px; min-height: 76px; padding: 18px 0; box-sizing: border-box; }
.ps-row + .ps-row, .appearance-row, .group-actions { border-top: 1px solid var(--xr-line-soft); }
.appearance-row { grid-template-columns: minmax(0, 1fr) 240px; gap: 4px 28px; min-height: 0; }
@media (max-width: 700px) {
  .appearance-row { grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .appearance-row select { width: min(100%, 280px); }
}
.ps-copy { min-width: 0; font-size: 13px; line-height: 1.5; }
.ps-copy p { margin: 5px 0 0; font-size: 12px; color: var(--xr-muted); line-height: 1.6; overflow-wrap: anywhere; }
.ps-copy small, .ps-unit { color: var(--xr-muted); font-size: 11px; }
input, select { box-sizing: border-box; width: 100%; min-width: 0; padding: 9px 11px; border: 1px solid var(--xr-line-soft); border-radius: 7px; font: inherit; font-size: 12px; color: var(--xr-text); background: var(--xr-surface-2); }
button { padding: 8px 12px; border: 0; border-radius: 7px; background: var(--xr-surface-3); color: var(--xr-text); font: inherit; font-size: 12px; cursor: pointer; }
button:hover:enabled { background: var(--xr-hover-bg); }
button:disabled { opacity: .5; cursor: default; }
.ps-row > button { justify-self: end; }
.ps-switch { width: 34px; height: 20px; padding: 2px; border: 0; border-radius: 20px; background: var(--xr-line-control); }
.ps-switch span { display: block; width: 16px; height: 16px; border-radius: 50%; background: white; transition: transform 140ms ease; }
.ps-switch.on { background: var(--xr-action-fill); }
.ps-switch.on span { transform: translateX(14px); }
.ps-switch:hover:enabled { background: var(--xr-muted); }
.ps-switch.on:hover:enabled { background: var(--xr-action-fill-hover); }
.group-actions { display: flex; justify-content: flex-end; padding: 12px 0; }
.save-btn { background: var(--xr-selected-bg); color: var(--xr-action-strong); }
.save-btn:hover:enabled { background: var(--xr-selected-hover-bg); }
.inline-note { font-size: 12px; line-height: 1.6; margin: 12px 0; }
.err { color: var(--xr-danger); }
.ok { color: var(--xr-success); }
.maintenance-settings { margin-top: 36px; }
.maintenance-settings summary { cursor: pointer; font-size: 13px; color: var(--xr-muted); padding: 10px 0; }
.maintenance-settings .settings-group { margin-top: 10px; }
.shutdown-btn { background: var(--xr-danger-soft, var(--xr-surface-soft)); color: var(--xr-danger); }
.shutdown-btn:hover:enabled { background: var(--xr-danger-surface); }
@media (max-width: 900px) { .ps-row { grid-template-columns: minmax(0,1fr); gap: 12px; } .ps-row:has(.ps-switch) { grid-template-columns: minmax(0,1fr) auto; } input, select { max-width: 100%; } .settings-group { padding: 0 16px; } }
</style>
