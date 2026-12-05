import { computed, ref, watch, type InjectionKey, type MaybeRefOrGetter, type Ref, toValue } from 'vue';
import { applyTail, type CerebellumClient, type LogTailPayload } from './api';
import { EventFeed, isTerminal, type FeedEntry, type WatcherEvent } from './events';
import { usePoller, type Poller } from './polling';

export interface WatchLogTail {
  feed: EventFeed;
  /** Bump-based dirty marker — EventFeed mutates in place (see the components' note on
   *  Vue ≥3.4 computed identity suppression). */
  version: Ref<number>;
  terminal: Ref<WatcherEvent | null>;
  poller: Poller;
}

/**
 * 共享 watch 日志 feed 的注入键:App.vue 在 setup 顶层以 useWatchLog(client,
 * viewedTaskId) 建立唯一实例并 provide 下发;「主窗口」(WatcherLanes) 三栏
 * 的判定栏 inject 这一份。「系统事件流」(WatcherStream) 2026-09 改读统一接口
 * GET /events 后不再消费它(自带 poller)。人工判定日志(HumanLogView)
 * 绑定的是 humanLogTaskId(pin 历史任务时与 viewedTaskId 分叉),语义不同源,
 * 不走此键、保留独立实例。
 */
/** Publish a fresh snapshot after in-place feed mutations so computed consumers update. */
export function useWatchLogEntries(log?: Pick<WatchLogTail, 'feed' | 'version'>) {
  return computed(() => {
    void log?.version.value;
    return log ? [...log.feed.entries] : [];
  });
}

export const watchLogFeedKey: InjectionKey<WatchLogTail> = Symbol('watch-log-feed');

/**
 * 单任务的 /tmp/vla_watch_{id}.log 字节游标 tailer。
 *
 * 旧注释曾声称「三栏监控与系统事件流两视图永不同时挂载」——自 App.vue 的 tabpane 全部
 * 改为 v-show 常驻挂载起即不成立:两个视图同时活着,若各自建实例,同一日志文件会被
 * 2-3 个 poller 并发重复读取,且各持一份 entries 内存。现在唯一实例建在 App.vue 经
 * watchLogFeedKey 下发(见上),本函数只负责 tail 语义本身:pin 切换重置、在途过期
 * 响应丢弃、generation 感知的同 id 重跑检测(丢块、重置、从头重读)。
 */
export function useWatchLog(
  client: CerebellumClient,
  taskId: MaybeRefOrGetter<string | null | undefined>,
): WatchLogTail {
  const feed = new EventFeed();
  const version = ref(0);
  const cursor = ref(0);
  /** Server launch stamp of the log being tailed (undefined until the first response). */
  let generation: number | undefined;
  const terminal = ref<WatcherEvent | null>(null);

  watch(
    () => toValue(taskId),
    () => {
      feed.reset();
      cursor.value = 0;
      generation = undefined;
      terminal.value = null;
      version.value++;
    },
  );

  async function pull(): Promise<void> {
    const id = toValue(taskId);
    if (!id) return;
    const tail: LogTailPayload = await client.logs(id, 'watch', cursor.value);
    // The pin may have changed mid-flight (or the server answered for another task on a
    // shared default) — never write a stale response into the now-visible task's view.
    if (toValue(taskId) !== id || (tail.task_id != null && tail.task_id !== id)) return;
    const applied = applyTail({ cursor: cursor.value, generation }, tail);
    generation = applied.generation;
    if (applied.restarted) {
      // Same task_id re-launched: the log file was truncated+recreated and this chunk was
      // sliced at the stale cursor — drop it and the old run's rows; next tick re-reads
      // the fresh file from 0.
      feed.reset();
      terminal.value = null;
      cursor.value = 0;
      version.value++;
      return;
    }
    cursor.value = applied.cursor;
    const added = feed.apply(applied.chunk, tail.truncated);
    if (added.length === 0) return;
    version.value++;
    const term = added.map((e: FeedEntry) => e.event).find(isTerminal);
    if (term) terminal.value = term;
  }

  // 1Hz live; once the watcher reached a terminal state the file won't grow except
  // for the exit line, so a relaxed tail is plenty.
  const poller = usePoller(pull, computed(() => (terminal.value ? 5000 : 1000)), {
    active: computed(() => toValue(taskId) != null),
    immediate: true,
  });

  return { feed, version, terminal, poller };
}
