import { computed, ref, watch, type InjectionKey, type Ref } from 'vue';
import { HttpError, type CerebellumClient, type MailBoxesPayload } from './api';
import { usePoller } from './polling';

export function useTaskMailboxes(client: CerebellumClient, taskId: Ref<string | null>) {
  // ── 邮件两栏（GET /mails）──────────────────────────────────────────────────
  /** 邮件范围：本 run（关联键命中）/ 全部（本机全账）。两栏共用一份数据，所以
   *  只有这一个开关——栏与栏说不同范围会让人对不上账。 */
  const mailScope = ref<'run' | 'all'>('run');
  const mailBoxes = ref<MailBoxesPayload | null>(null);
  /** 服务端未提供 /mails（旧镜像 + 新页面）：如实说明，不假装「信箱是空的」。 */
  const mailUnsupported = ref(false);
  const mailError = ref<string | null>(null);
  /** 首读/换范围在读：此时既不显示空态（还没读到，凭什么说没有）也不显示上一轮的
   *  数据（它属于另一个范围）。稳态轮询不置位——有数据就一直显示数据。 */
  const mailLoading = ref(false);
  /** 内容签名：只有真的变了才换 ref —— 120 张卡不必每轮重渲染。 */
  let mailSignature = '';

  async function pullMails(): Promise<void> {
    const id = taskId.value;
    if (!id) return;
    const scope = mailScope.value;
    if (mailBoxes.value == null) mailLoading.value = true;
    let payload: MailBoxesPayload;
    try {
      payload = await client.mails(id, scope);
    } catch (err) {
      // 在途过期响应/范围已被切走时不要写错误状态（用户看的是新的那一栏）。
      if (taskId.value !== id || mailScope.value !== scope) return;
      if (err instanceof HttpError && err.status === 404) {
        mailUnsupported.value = true;
        mailError.value = null;
        mailLoading.value = false;
        return;
      }
      mailUnsupported.value = false;
      mailLoading.value = false;
      mailError.value = err instanceof Error ? err.message : String(err);
      return;
    }
    // 任务或范围在请求在途时变过：丢弃（与共享 feed 的在途过期丢弃同款）。
    if (taskId.value !== id || mailScope.value !== scope) return;
    mailLoading.value = false;
    mailUnsupported.value = false;
    mailError.value = null;
    const signature = JSON.stringify([
      scope,
      payload.out.map((node) => node.message_id),
      payload.in.map((node) => node.message_id),
      payload.sources?.out?.matched ?? null,
      payload.sources?.in?.matched ?? null,
      payload.sources?.out?.omitted ?? null,
      payload.sources?.in?.omitted ?? null,
    ]);
    if (signature === mailSignature) return;
    mailSignature = signature;
    mailBoxes.value = payload;
  }

  // 邮件是低频事件：2s 一轮足够「跟着看」，不必像判定流那样 1Hz。
  const mailPoller = usePoller(pullMails, 2000, {
    active: computed(() => taskId.value != null),
    immediate: true,
  });

  function setMailScope(scope: 'run' | 'all'): void {
    if (mailScope.value === scope) return;
    mailScope.value = scope;
    reset();
    mailLoading.value = true;
    void mailPoller.tick();
  }

  function reset(): void {
    mailSignature = '';
    mailBoxes.value = null;
    mailError.value = null;
    mailUnsupported.value = false;
    mailLoading.value = false;
  }

  watch(taskId, () => {
    reset();
    if (taskId.value) void mailPoller.tick();
  });

  return { mailScope, mailBoxes, mailUnsupported, mailError, mailLoading, setMailScope };
}

export const taskMailboxesKey: InjectionKey<ReturnType<typeof useTaskMailboxes>> = Symbol('task-mailboxes');
