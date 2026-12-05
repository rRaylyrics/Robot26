<script setup lang="ts">
import UiTooltip from './UiTooltip.vue';
import { t as tr } from '../i18n';
/**
 * 任务卡片生成对话框（专业模式「生成卡片」入口；父层 v-if 控制显隐）。
 *
 * 业务流：技术员在专业模式配好任务 → 打开本对话框 →（可选）写/说一段
 * 「需求速记」→ 点「✨ 生成卡片文案」自动填标题/摘要/注意事项（用途档位在用户
 * 没手动选过时也一并判定回填）→ 确认/填写署名（created_by 归因：未填必输、
 * 沿用预填身份需确认一次）→ 保存（POST /cards，服务端补 card_id/时间戳）
 * → 复制卡片文本发飞书 → 执行员粘贴导入（CollectorConsole）。
 *
 * 密钥纪律（显式交付通道）：所选的 VLM 判定方案会把 vlm_api_key 随卡带出
 * （「用了谁，导出谁」——导入端有谁是什么）；本对话框对随卡外发的密钥做
 * 明文风险提示（卡片文本发飞书 = 离开本机）。人工方案不导 VLM 组，无密钥
 * 无提示；不带密钥的导入仍走部署 env / 执行模式会话一次性输入。
 *
 * 批次一组件（只写不挂载）：cardsApi 经 props 注入（接口见 taskCard.ts 的
 * TaskCardsApi），RunForm 的「生成卡片」按钮与 api.ts 实现在批次二接线。
 */
import { computed, ref } from 'vue';
import type { CerebellumClient } from '../api';
import { isValidOperatorId } from '../operator';
import {
  canonicalCardForExport,
  normalizeCardTags,
  sanitizeCardGroupParams,
  secretKeysCarried,
  type TaskCard,
  type TaskCardDraft,
  type TaskCardGroup,
  type TaskCardPurpose,
  type TaskCardType,
  type TaskCardsApi,
} from '../taskCard';
import { useVoiceInput } from '../voiceInput';
import MicWaveform from './MicWaveform.vue';

/** RunForm 的分组快照形状（title 键；落卡时归一为 panel）。 */
type ConfigGroupLike = { panel?: string; title?: string; params: Record<string, unknown> };

const props = defineProps<{
  cardsApi: TaskCardsApi;
  /** 当前表单的指令块（single 的 instruction/task/detail 或 list 的 steps）。 */
  instruction: {
    mode: 'single' | 'instruction-list';
    instruction: string;
    task: string;
    detail: string;
    steps: string[];
  };
  /** buildConfigGroups() 的实时快照（含 System 0 组也原样透传）。 */
  groups: ConfigGroupLike[];
  /** 随卡走的 VLA 后端条目（可选）。 */
  vlaBackendDef?: Record<string, unknown> | null;
  /** 当前操作人员 ID（创建者归因；服务端也会从会话再核一遍）。 */
  createdBy: string;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'saved', card: TaskCard): void;
  /** 署名确认/填写后同步全局操作人员 ID（记账卡片 created_by 的同一份身份）。 */
  (e: 'operator', id: string): void;
}>();

/* ── 创建者署名（created_by 归因；本平台唯一的身份填写入口）──────────────────
 * 卡片文本要发出去，署名是谁生成的必须当场定：
 *   - 从未签过名（props.createdBy 为空）→ 此处必填才能保存；
 *   - 已带身份（上次署名预填）→ 保存前走一次确认步（再次点击），防顺手把别人的
 *     机器/会话里的身份签进无人认领的卡片。
 * 署名即全局操作人员 ID（卡片归属人）：保存成功后 emit('operator') 经 RunForm →
 * App 落 localStorage，下次打开本框预填；改名（本框内动过）本身即显式确认。
 * 与执行人 ID 无关——那是 CollectorConsole 的每卡会话级身份。 */
const signer = ref(props.createdBy);
const signerTouched = ref(false);
const signerConfirmed = ref(false);
const signerNote = ref<{ ok: boolean; text: string } | null>(null);

const purpose = ref<TaskCardPurpose>('collection');
const cardType = ref<TaskCardType>('experience');
const tagsText = ref('');
const tagsTouched = ref(false);
/** 手动动过「用途」下拉即置位：之后卡片文案 AI 只填写文案、不再覆盖用途档位
 *  （与署名 touched 同理——用户显式选过的档位不许被静默改判）。 */
const title = ref('');
const summary = ref('');
const notes = ref('');
const suggestBusy = ref(false);
const suggestNote = ref<{ ok: boolean; text: string } | null>(null);
const saveBusy = ref(false);
const saveError = ref('');
const savedCard = ref<TaskCard | null>(null);
const copyNote = ref<{ ok: boolean; text: string } | null>(null);
const copyArea = ref<HTMLTextAreaElement | null>(null);

/** 卡片文案是给下一位执行员看的，不把模型偶尔生成的长句原样当标题。
 * 标题在列表里只保留一个清楚的动作/对象短语；摘要和注意事项则保留完整
 * 事实，只做空白归一与 UI 侧的温和长度保护。 */
const CARD_TITLE_UI_MAX = 40;
const CARD_SUMMARY_UI_MAX = 160;
const CARD_NOTES_UI_MAX = 360;

function normalizeCopy(value: unknown): string {
  return String(value ?? '')
    .replace(/[\u0000-\u001f\u007f]/g, ' ')
    .replace(/\s+/g, ' ')
    .replace(/^[「『“\"']+|[」』”\"']+$/g, '')
    .trim();
}

function compactTitle(value: unknown, fallback = ''): string {
  let text = normalizeCopy(value)
    .replace(/^(?:任务卡片?|任务名称|卡片标题|标题)\s*[:：-]?\s*/i, '')
    .replace(/^(?:请|帮我|需要|用于)\s*/, '');
  // 模型常把标题写成一句带解释的长句；取第一个完整短语，保留动作和对象。
  const firstPhrase = text.split(/[。！？!?；;|｜]/)[0]?.trim();
  if (firstPhrase && firstPhrase.length >= 4) text = firstPhrase;
  if (text.length > CARD_TITLE_UI_MAX) {
    text = `${text.slice(0, CARD_TITLE_UI_MAX - 1).trim()}…`;
  }
  if (text) return text;
  const safeFallback = normalizeCopy(fallback);
  return safeFallback.length > CARD_TITLE_UI_MAX
    ? `${safeFallback.slice(0, CARD_TITLE_UI_MAX - 1).trim()}…`
    : safeFallback;
}

function compactSummary(value: unknown): string {
  const text = normalizeCopy(value);
  return text.length > CARD_SUMMARY_UI_MAX
    ? `${text.slice(0, CARD_SUMMARY_UI_MAX - 1).trim()}…`
    : text;
}

function compactNotes(value: unknown): string {
  const text = normalizeCopy(value);
  return text.length > CARD_NOTES_UI_MAX
    ? `${text.slice(0, CARD_NOTES_UI_MAX - 1).trim()}…`
    : text;
}

/* ── 需求速记（卡片文案的主轴输入 + 可选语音录入）──────────────────────────────
 * 用户随手用自然语言（或按住 🎤 语音）描述任务背景与意图：点「✨ 生成卡片文案」时
 * 连同当前表单配置/指令快照一起发给 /cards/suggest-title——速记非空 = 最高优先
 * 级（服务端 prompt 纪律），没写 = 只看已选配置生成；回包回填标题/摘要/注意
 * 事项，并在用户没手动选过用途时连用途档位一并回填。 */
const brief = ref('');
/** 一次语音开工前的手打内容：识别文本（含流式部分识别的滚动文本）都在其后续写，
 *  不回吞手打的事实。 */
let briefBase = '';

// RunForm 注入的 cardsApi 实为完整 CerebellumClient（api.ts：TaskCardDialog 经
// props 直接收 client）——语音输入（useVoiceInput 的 ASR 端点链）复用同一实例。
const voiceClient = props.cardsApi as unknown as CerebellumClient;
const voice = useVoiceInput(voiceClient, (text, meta) => {
  brief.value = briefBase ? `${briefBase} ${text}` : text;
  // 完成提示只有整段识别/流式终稿会被内核采用（部分识别的返回值被忽略）。
  return tr('识别文本已填入速记{0}——可修改后点「✨ 生成卡片文案」。', { '0': meta.language ? `（${meta.language}）` : '' });
});
const voiceActive = computed(() => voice.active.value);
const recording = computed(() => voice.recording.value);
const recognizing = computed(() => voice.recognizing.value);
const voiceHint = computed(() => voice.hint.value);
const liveMic = computed(() => voice.liveMic.value);

/** 🎤 按钮：录音中 = 停止并识别；否则开录（先锚住手打底稿，识别文本在其后续写）。 */
function toggleVoice(): void {
  if (!voice.recording.value) briefBase = brief.value.trim();
  voice.toggle();
}

/** 关框统一收口：丢录音/销流式会话，不上传识别。 */
function closeDialog(): void {
  voice.cancel();
  emit('close');
}

/** 卡片文本（保存后展示/复制；标准 2 空格缩进，中文不转义，便于飞书阅读与审阅）。 */
const cardText = computed(() =>
  savedCard.value ? JSON.stringify(stripRuntime(savedCard.value), null, 2) : '');

function stripRuntime(card: TaskCard): Record<string, unknown> {
  return canonicalCardForExport(card);
}

/** 密钥键的中文名（风险提示里给用户看语义，不是裸 key 名）。 */
const SECRET_KEY_LABELS: Record<string, string> = {
  vlm_api_key: '判定模型密钥（vlm_api_key）',
  llm_api_key: '平台基座模型密钥（llm_api_key）',
};

/** 本次导出实际随卡外发的密钥（有值才算；空串=未填不进卡）。人工方案不导
 *  VLM 组 → 恒为空 → 无提示。 */
const carriedSecretKeys = computed<string[]>(() =>
  props.groups.flatMap((group) => secretKeysCarried(group.params)),
);

/** 生成前的核对摘要：完整 VLA 对象仍原样随卡保存，这里只展示 URL/协议等
 * 元数据，不回显任何密钥。 */
const vlaCardSummary = computed(() => {
  const def = props.vlaBackendDef;
  if (!def || typeof def !== 'object') return '';
  const value = def as Record<string, unknown>;
  const profile = value.profile as Record<string, unknown> | undefined;
  const state = profile?.state as Record<string, unknown> | undefined;
  const views = Array.isArray(profile?.views) ? profile.views.length : 0;
  const uri = typeof value.uri === 'string' ? value.uri : tr('未填写 URL');
  const name = String(value.label || value.id || tr('未命名 VLA'));
  const transport = String(value.transport || 'harrix-msgpack');
  const pose = state?.pose === 'quat_xyzw' ? tr('四元数') : tr('欧拉角');
  return tr('{0} · {1} · {2} · {3} 路相机 · {4}', { '0': name, '1': uri, '2': transport, '3': views, '4': pose });
});
/** 模型执行卡必须携带可迁移的 VLA 注册表定义；只有 backend id 的卡片在
 * 另一台机器上无法保证 URL/协议/profile 一致，宁可在保存前明确拦住。 */
const vlaDefinitionMissing = computed(() => {
  const execution = props.groups
    .flatMap((group) => Object.entries(group.params ?? {}))
    .find(([key]) => key === 'execution_scheme')?.[1];
  return execution === 'model' && !props.vlaBackendDef;
});
const system0CardSummary = computed(() => {
  const group = props.groups.find((item) => (item.panel ?? item.title) === 'system0');
  const params = group?.params ?? {};
  if (!group) return '';
  const selected = String(params.system0 || params.selected || tr('未声明'));
  return `${selected}${params.gripper_reverse === true ? tr(' · 夹爪反转') : ''}${params.master_follow === true ? tr(' · 主从跟随') : ''}`;
});
const exportedPanelNames = computed(() => props.groups
  .map((group) => group.panel ?? group.title)
  .filter((name): name is string => !!name));

/** 指令块文本化（给 LLM 与「未保存提示」用）。 */
const instructionDigest = computed(() => {
  const block = props.instruction;
  if (block.mode === 'instruction-list') {
    const steps = block.steps.filter(Boolean).join('；');
    const task = block.task.trim();
    return task && steps ? `${task}：${steps}` : task || steps;
  }
  const main = (block.instruction || block.task).trim();
  const detail = block.detail.trim();
  if (main && detail) return `${main}（${detail}）`;
  return main || detail;
});

function buildDraft(): TaskCardDraft {
  const groups: TaskCardGroup[] = props.groups
    .map((group) => ({
      panel: (group.panel ?? group.title ?? '').trim(),
      params: sanitizeCardGroupParams(group.params),
    }))
    .filter((group) => group.panel && Object.keys(group.params).length > 0);
  const block = props.instruction;
  // 身份字段（kind/schema_version/card_id/时间戳/runtime）由服务端补齐——
  // 草稿只带内容（TaskCardDraft 的类型边界即此纪律）。
  return {
    // Keep the stored copy aligned with what the preview shows. The server still
    // owns the authoritative schema limits; this merely prevents an accidental
    // paste/model response from re-introducing a wall of text at save time.
    title: compactTitle(title.value, instructionDigest.value || brief.value),
    summary: compactSummary(summary.value),
    purpose: purpose.value,
    card_type: cardType.value,
    tags: normalizeCardTags(tagsText.value),
    created_by: signer.value.trim(),
    instruction: block.mode === 'single'
      ? {
          mode: 'single',
          instruction: block.instruction.trim(),
          task: block.task.trim(),
          detail: block.detail.trim(),
        }
      : {
          mode: 'instruction-list',
          // Plan 的总目标不是某一步；它必须和 steps 一起进入卡片，
          // 否则跨机器导入后 VLA/Watcher 会丢失 episode 上下文。
          ...(block.task.trim() ? { task: block.task.trim() } : {}),
          steps: block.steps,
        },
    ...(groups.length ? { groups } : {}),
    ...(props.vlaBackendDef ? { vla_backend_def: props.vlaBackendDef } : {}),
    ...(compactNotes(notes.value) ? { collector_notes: compactNotes(notes.value) } : {}),
  };
}

/** ✨生成卡片文案：速记（最高优先级）+ 当前配置快照 → 回填标题/摘要/注意事项，
 *  并在用户没手动选过用途时连用途档位一并回填。失败（未配置 400 / 调用失败
 *  502）不覆盖任何已填字段。 */
async function suggest(): Promise<void> {
  if (suggestBusy.value) return;
  suggestBusy.value = true;
  suggestNote.value = null;
  try {
    const out = await props.cardsApi.suggestTitle({
      instruction: instructionDigest.value,
      instruction_mode: props.instruction.mode,
      instruction_steps: props.instruction.steps,
      purpose: purpose.value,
      user_brief: brief.value.trim(),
      draft_title: title.value.trim(),
      draft_summary: summary.value.trim(),
      draft_notes: notes.value.trim(),
      groups: (props.groups ?? []).map((g) => ({
        panel: g.panel ?? g.title ?? '',
        params: sanitizeCardGroupParams(g.params),
      })).filter((g) => g.panel),
      vla_backend_def: props.vlaBackendDef ?? undefined,
    });
    title.value = compactTitle(out.title, instructionDigest.value || brief.value);
    summary.value = compactSummary(out.summary);
    if (typeof out.collector_notes === 'string') notes.value = compactNotes(out.collector_notes);
    if (!tagsTouched.value && Array.isArray(out.tags) && out.tags.length) {
      tagsText.value = normalizeCardTags(out.tags).join(', ');
    }
    suggestNote.value = {
      ok: true,
      text: tr('已生成，可直接修改。'),
    };
  } catch (err) {
    suggestNote.value = {
      ok: false,
      text: err instanceof Error ? err.message : String(err),
    };
  } finally {
    suggestBusy.value = false;
  }
}

/** 署名门（保存前置）：没填提示输入、非法拒、沿用预填身份需确认一次。
 *  返回 true = 通过可保存；返回 false = 已把拦截原因写进 signerNote / saveError。 */
function gateSigner(): boolean {
  const name = signer.value.trim();
  signerNote.value = null;
  if (!name) {
    signerNote.value = { ok: false, text: tr('请先填写署名（卡片要记 generated_by——谁生成的任务卡）。') };
    return false;
  }
  if (!isValidOperatorId(name)) {
    signerNote.value = {
      ok: false,
      text: tr('署名需为字母/数字开头，可含 . _ -（≤64 字，与操作人员 ID 同一份白名单）。'),
    };
    return false;
  }
  // 沿用上次署名预填且从未在本框确认过 → 先确认再保存（本框内打过字 = 显式确认）。
  if (!signerTouched.value && !signerConfirmed.value) {
    signerConfirmed.value = true;
    signerNote.value = {
      ok: true,
      text: tr('将以「{0}」署名保存这张卡片——确认无误请再点一次「保存并生成卡片」。', { '0': name }),
    };
    return false;
  }
  return true;
}

async function save(): Promise<void> {
  if (saveBusy.value || savedCard.value) return;
  if (vlaDefinitionMissing.value) {
    saveError.value = tr('当前是模型执行，但没有取得所选 VLA 的完整定义（URL、协议和 profile）。请先刷新/保存 VLA 接入后再生成卡片，避免导出只能在本机工作的 ID。');
    return;
  }
  if (!gateSigner()) return;
  if (!normalizeCopy(title.value)) {
    saveError.value = tr('标题不能为空（可点「生成卡片文案」）。');
    return;
  }
  saveBusy.value = true;
  saveError.value = '';
  try {
    const card = await props.cardsApi.create(buildDraft());
    savedCard.value = card;
    voice.cancel(); // 进入保存成功页：速记区的语音会话收口
    copyNote.value = null;
    // 署名与全局操作人员 ID 同一份：回写顶栏/localStorage，后续 /run 归因一致。
    emit('operator', signer.value.trim());
    emit('saved', card);
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : String(err);
  } finally {
    saveBusy.value = false;
  }
}

/** 复制卡片文本：clipboard API 失败（http 直开）退回选中 + execCommand。 */
async function copyText(): Promise<void> {
  const text = cardText.value;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    copyNote.value = { ok: true, text: tr('已复制——粘贴到飞书发给执行员。') };
    return;
  } catch {
    // 非安全上下文：走选中 fallback。
  }
  const area = copyArea.value;
  if (!area) return;
  area.focus();
  area.select();
  try {
    const ok = document.execCommand('copy');
    copyNote.value = {
      ok,
      text: ok ? tr('已复制——粘贴到飞书发给执行员。') : tr('自动复制失败：框内已是全选状态，按 Ctrl+C 拷贝。'),
    };
  } catch {
    copyNote.value = { ok: false, text: tr('自动复制失败：请全选上面的文本手动拷贝。') };
  }
}
</script>

<template>
  <div class="dialog-mask" @click.self="closeDialog">
    <div class="dialog-card">
      <header class="dlg-head">
        <div>
          <div class="eyebrow">CARD DELIVERY</div>
          <h3>{{ tr('把这次配置交给下一位执行员') }}</h3>
          <p class="dlg-subtitle">{{ tr('任务、执行方案和判定设置会一起封装；这里的 AI 只帮你写卡片文案。') }}</p>
        </div>
        <button class="close-btn" :aria-label="tr('关闭卡片生成器')" @click="closeDialog"><UiTooltip parent-trigger :label="tr('关闭卡片生成器')">×</UiTooltip></button>
      </header>

      <!-- 保存成功：展示卡片文本 + 复制；不再编辑 -->
      <template v-if="savedCard">
        <div class="saved-banner">
          <span class="saved-mark">✓</span>
          <div>
            <strong>{{ tr('卡片已就位') }}</strong>
            <p>「{{ savedCard.title }}{{ tr('」已保存。下一位执行员导入这段文本，就能复现同一套配置。') }}</p>
            <code>{{ savedCard.card_id }}</code>
          </div>
        </div>
        <textarea ref="copyArea" class="card-text" readonly :value="cardText" rows="6" />
        <div class="row">
          <button class="primary" @click="copyText">{{ tr('复制卡片文本') }}</button>
          <button class="ghost" @click="closeDialog">{{ tr('回到表单') }}</button>
        </div>
        <p v-if="carriedSecretKeys.length" class="hint secret-warn">
          {{ tr('⚠️ 上方卡片文本含明文密钥——只经可信通道外发。') }}
        </p>
        <p v-if="copyNote" class="hint" :class="copyNote.ok ? 'ok' : 'bad'">{{ copyNote.text }}</p>
      </template>

      <template v-else>
        <div class="config-snapshot">
          <span class="section-kicker">{{ tr('已确认的运行配置') }}</span>
          <p>{{ tr('任务与执行配置会随卡保存。') }}</p>
          <details class="snapshot-more">
            <summary>{{ tr('查看配置摘要 ·') }} {{ exportedPanelNames.length }} {{ tr('个分区') }}</summary>
            <div class="snapshot-details">
              <div v-if="vlaCardSummary" class="snapshot-detail"><b>{{ tr('动作模型') }}</b><span>{{ vlaCardSummary }}</span></div>
              <div v-else-if="vlaDefinitionMissing" class="snapshot-detail missing"><b>{{ tr('动作模型') }}</b><span>{{ tr('缺少完整 VLA 定义，暂不能保存。') }}</span></div>
              <div v-else class="snapshot-detail muted"><b>{{ tr('动作模型') }}</b><span>{{ tr('人工遥操，不携带 VLA。') }}</span></div>
              <div v-if="system0CardSummary" class="snapshot-detail"><b>{{ tr('执行层') }}</b><span>{{ system0CardSummary }}</span></div>
              <div class="snapshot-detail"><b>{{ tr('随卡分区') }}</b><span>{{ exportedPanelNames.join(' · ') || tr('无') }}</span></div>
            </div>
          </details>
        </div>
        <p v-if="carriedSecretKeys.length" class="hint secret-warn">
          {{ tr('⚠️ 本卡片将携带') }} <b>{{ carriedSecretKeys.map((key) => SECRET_KEY_LABELS[key] ?? key).join('、') }}</b>
          {{ tr('——卡片文本为明文，复制外发（飞书等）后接收方即可见并可直接调用模型。 请只经可信通道传递；不想带密钥就把表单里的密钥框清空再生成。') }}
        </p>
        <p v-else class="hint">
          {{ tr('不携带密钥；接收方使用本机配置。') }}
        </p>

        <!-- 卡片专属 AI：只处理标题/摘要/执行提示，绝不改任务指令、Plan、
             Watcher 或硬件开关。 -->
        <details class="copy-assist">
          <summary class="copy-assist-head">
            <div>
              <span class="section-kicker">{{ tr('卡片文案助手') }}</span>
              <strong>{{ tr('快速生成卡片文案') }}</strong>
            </div>
            <span class="scope-chip">{{ tr('只填文案') }}</span>
          </summary>
          <div class="copy-assist-body">
            <p class="hint">{{ tr('AI 只生成标题、简介、提醒和标签，不改执行配置。') }}</p>
            <label class="field">
              <span>{{ tr('补充一句（可选）') }}{{ voiceActive ? tr('· 可语音输入') : '' }}</span>
              <textarea
                v-model="brief"
                rows="2"
                maxlength="2000"
                :placeholder="tr('例如：演示右臂把红杯放进抽屉，重点看接管和回放。')"
              />
            </label>
            <div class="quick-row">
              <button
                v-if="voiceActive"
                class="ghost mic"
                :class="{ recording }"
                :disabled="recognizing"
                :title="recording ? tr('停止并识别') : tr('语音速记（识别文本会接在已有内容后）')"
                @click="toggleVoice"
              >
                {{ recognizing ? tr('识别中…') : recording ? tr('■ 停止并识别') : tr('🎤 口述') }}
              </button>
              <button class="primary ai-btn" :disabled="suggestBusy" @click="suggest">
                {{ suggestBusy ? tr('生成中…') : tr('✨ AI 优化') }}
              </button>
            </div>
            <div v-if="recording && liveMic" class="wave">
              <MicWaveform :stream="liveMic" />
            </div>
            <p v-if="voiceHint" class="hint">{{ voiceHint }}</p>
            <p v-if="suggestNote" class="hint" :class="suggestNote.ok ? 'ok' : 'bad'">{{ suggestNote.text }}</p>
          </div>
        </details>

        <div class="identity-row">
          <label class="field">
            <span>{{ tr('署名（记进卡片）') }}</span>
            <input
              v-model="signer"
              :placeholder="tr('你的操作人员 ID')"
              maxlength="64"
              @input="signerTouched = true; signerConfirmed = false; signerNote = null"
            />
            <small>{{ tr('让接收方知道这张卡从谁的配置来。') }}</small>
          </label>
        </div>

        <div class="task-preview">
          <span class="section-kicker">{{ tr('任务内容预览') }}</span>
          <p class="digest">{{ instructionDigest || tr('还没有填写任务；先回到左侧写一句目标。') }}</p>
        </div>

        <section class="copy-fields">
          <div class="section-kicker">{{ tr('卡片上显示的文字') }}</div>
          <label class="field title-field">
            <span>{{ tr('标题') }} <small>{{ tr('建议 40 字以内') }}</small></span>
            <input v-model="title" :maxlength="CARD_TITLE_UI_MAX" :placeholder="tr('例如：红杯入抽屉 · 右臂演示')" />
          </label>

          <label class="field summary-field">
            <span>{{ tr('给人的介绍') }} <small>{{ tr('1～2 句，告诉执行员这张卡要做什么') }}</small></span>
            <textarea v-model="summary" rows="2" :maxlength="CARD_SUMMARY_UI_MAX" :placeholder="tr('例如：右臂抓取演示，重点观察接管和回放。')" />
          </label>

          <label class="field notes-field">
            <span>{{ tr('执行前提醒') }} <small>{{ tr('可选') }}</small></span>
            <textarea v-model="notes" rows="2" :maxlength="CARD_NOTES_UI_MAX" :placeholder="tr('例如：开始前确认目标在相机视野内。')" />
          </label>

          <label class="field tags-field">
            <span>{{ tr('标签') }} <small>{{ tr('逗号分隔 · 用标签描述用途、能力和场景') }}</small></span>
            <input v-model="tagsText" maxlength="1200" :placeholder="tr('整理衣物, 双臂, 精细抓取')" @input="tagsTouched = true" />
          </label>
        </section>

        <div class="row save-row">
          <button class="primary save-btn" :disabled="saveBusy" @click="save">
            {{ saveBusy ? tr('正在保存…') : tr('保存这张卡片') }}
          </button>
          <p v-if="signerNote || saveError" class="hint save-note" :class="signerNote?.ok === false || saveError ? 'bad' : 'ok'">
            {{ signerNote?.text || saveError }}
          </p>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.dialog-mask {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
  background: rgba(20, 37, 83, 0.32);
  backdrop-filter: blur(8px);
}

.dialog-card {
  width: min(600px, calc(100vw - 28px));
  box-sizing: border-box;
  max-height: min(700px, calc(100vh - 24px));
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 9px;
  padding: 16px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 17px;
  background: var(--xr-surface);
  color: var(--xr-info);
  box-shadow: 0 24px 70px rgba(20, 37, 83, .20);
}

.dlg-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding-bottom: 4px;
  border-bottom: 1px solid var(--xr-line-soft);
}

.eyebrow,
.section-kicker {
  color: var(--xr-info);
  font-size: var(--xr-fs-micro);
  font-weight: 800;
  letter-spacing: .14em;
  text-transform: uppercase;
}

.dlg-head h3 {
  margin: 4px 0 4px;
  color: var(--xr-info);
  font-size: 20px;
  line-height: 1.25;
  letter-spacing: -.02em;
}

.dlg-subtitle {
  margin: 0;
  color: var(--xr-text-3);
  font-size: var(--xr-fs-caption);
  line-height: 1.45;
}

.close-btn {
  flex: none;
  width: 30px;
  height: 30px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 50%;
  color: var(--xr-info);
  background: var(--xr-surface-soft);
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
}
.close-btn:hover { color: var(--xr-text); border-color: var(--xr-control-hover-line); background: var(--xr-hover-bg); }

.config-snapshot,
.copy-assist,
.task-preview,
.copy-fields {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--xr-line-soft);
  border-radius: 11px;
  background: var(--xr-surface);
}

.config-snapshot p,
.copy-assist .hint {
  margin: 0;
  color: var(--xr-text-2);
  font-size: var(--xr-fs-caption);
  line-height: 1.5;
}

.scope-chip {
  display: inline-flex;
  align-items: center;
  padding: 3px 7px;
  border: 1px solid var(--xr-info-line);
  border-radius: 999px;
  color: var(--xr-info);
  background: var(--xr-surface-soft);
  font-size: var(--xr-fs-micro);
  line-height: 1.2;
}
.snapshot-chips span:nth-child(4) { color: var(--xr-pink-700); border-color: var(--xr-pink-100); background: var(--xr-surface); }
.snapshot-details {
  display: grid;
  gap: 5px;
  padding-top: 3px;
}
.snapshot-detail {
  display: grid;
  grid-template-columns: 66px minmax(0, 1fr);
  gap: 8px;
  color: var(--xr-info);
  font-size: var(--xr-fs-micro);
  line-height: 1.4;
}
.snapshot-detail b { color: var(--xr-info); font-weight: 800; }
.snapshot-detail span { min-width: 0; overflow-wrap: anywhere; }
.snapshot-detail.muted { color: var(--xr-text-3); }
.snapshot-detail.missing { color: var(--xr-pink-700); }
.snapshot-detail.missing b { color: var(--xr-pink-700); }

.copy-assist {
  border-color: var(--xr-line-soft);
  background: linear-gradient(145deg, var(--xr-surface), var(--xr-surface));
}
.copy-assist-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; cursor: pointer; list-style: none; }
.copy-assist-head::-webkit-details-marker { display: none; }
.copy-assist-head > div { display: flex; flex-direction: column; gap: 2px; }
.copy-assist-head strong { color: var(--xr-violet); font-size: var(--xr-fs-title); }
.scope-chip { color: var(--xr-pink-700); border-color: var(--xr-pink-100); background: var(--xr-surface); }
.copy-assist-body { display: flex; flex-direction: column; gap: 8px; padding-top: 9px; }

.identity-row { display: flex; }
.identity-row .field { width: min(320px, 100%); }

.task-preview { border-style: dashed; background: var(--xr-surface); }
.digest {
  margin: 0;
  color: var(--xr-info);
  font-size: var(--xr-fs-body);
  line-height: 1.5;
}

.copy-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 9px 10px;
  background: var(--xr-surface);
}
.copy-fields > .section-kicker { padding-bottom: 2px; border-bottom: 1px solid var(--xr-line-soft); }
.copy-fields > .section-kicker,
.summary-field,
.notes-field { grid-column: 1 / -1; }

.row { display: flex; align-items: center; gap: 10px; }
.save-row { align-items: flex-start; flex-wrap: wrap; padding-top: 2px; }
.save-btn { flex-shrink: 0; }
.save-note { flex: 1; min-width: 200px; margin-top: 7px; line-height: 1.45; }

.field { display: flex; flex-direction: column; gap: 5px; font-size: var(--xr-fs-body); }
.field > span:first-child { color: var(--xr-info); font-weight: 700; }
.field > span small { color: var(--xr-text-3); font-size: var(--xr-fs-micro); font-weight: 500; }
.field > small { color: var(--xr-text-3); font-size: var(--xr-fs-micro); line-height: 1.3; }

.quick-row { display: flex; align-items: center; gap: 8px; }
.quick-row .ai-btn { flex: 1; }
button.mic.recording { color: var(--xr-pink-700); border-color: var(--xr-pink-100); background: var(--xr-surface-soft); }
.wave { padding: 3px 7px; border: 1px solid var(--xr-line-soft); border-radius: 8px; background: var(--xr-surface); }

.hint { margin: 0; color: var(--xr-text-2); font-size: var(--xr-fs-caption); line-height: 1.45; }
.hint.ok { color: var(--xr-ok-strong); }
.hint.bad { color: var(--xr-danger); }
.hint.secret-warn { padding: 8px 10px; border: 1px solid var(--xr-warn-line); border-radius: var(--xr-radius-sm); color: var(--xr-warn); background: var(--xr-warn-surface); }

.card-text { width: 100%; min-height: 150px; box-sizing: border-box; overflow-x: auto; padding: 10px; border: 1px solid var(--xr-line-soft); border-radius: var(--xr-radius-sm); color: var(--xr-info); background: var(--xr-surface); font: var(--xr-fs-body)/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre; }

button.primary,
button.ghost {
  border-radius: 8px;
  padding: 8px 13px;
  font-size: var(--xr-fs-body);
  font-weight: 700;
  cursor: pointer;
}
button.primary { border: 0; color: #fff; background: linear-gradient(135deg, #2f6bff, #477eff); box-shadow: 0 5px 12px rgba(47,107,255,.18); }
button.primary:hover { filter: brightness(1.04); }
button.ghost { border: 1px solid var(--xr-line-soft); color: var(--xr-info); background: var(--xr-surface-soft); }
button.ghost:hover { border-color: var(--xr-info-line); color: var(--xr-info); background: var(--xr-surface-soft); }
button:disabled { opacity: .55; cursor: default; }
input,
select,
textarea { width: 100%; box-sizing: border-box; border: 1px solid var(--xr-line); border-radius: 8px; padding: 8px 9px; color: var(--xr-info); background: var(--xr-control-bg); font: inherit; font-size: var(--xr-fs-body); }
input:focus,
select:focus,
textarea:focus { border-color: var(--xr-info-line); outline: 0; box-shadow: 0 0 0 3px rgba(47,107,255,.10); }
textarea { resize: vertical; }

.saved-banner { display: flex; align-items: flex-start; gap: 10px; padding: 12px; border: 1px solid var(--xr-ok-line); border-radius: 11px; color: var(--xr-ok-strong); background: var(--xr-surface-soft); }
.saved-mark { display: grid; place-items: center; flex: none; width: 23px; height: 23px; border-radius: 50%; color: #fff; background: #2e9e68; font-weight: 800; }
.saved-banner strong { color: var(--xr-ok-strong); font-size: var(--xr-fs-title); }
.saved-banner p { margin: 3px 0; color: var(--xr-text-soft); font-size: var(--xr-fs-caption); line-height: 1.45; }
.saved-banner code { color: var(--xr-text-3); font: var(--xr-fs-micro) ui-monospace, monospace; }

@media (max-width: 560px) {
  .dialog-mask { padding: 8px; }
  .dialog-card { width: 100%; max-height: calc(100vh - 16px); padding: 16px; border-radius: 14px; }
  .copy-fields { grid-template-columns: 1fr; }
  .copy-fields > .section-kicker,
  .summary-field,
  .notes-field { grid-column: auto; }
  .dlg-head h3 { font-size: var(--xr-fs-display); }
}
</style>
