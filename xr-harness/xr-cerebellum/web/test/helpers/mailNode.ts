import type { ReplayMailNode } from '../../src/replayTimeline';

/** Mails 轨道节点共享夹具（audit finding #10）：默认一封 Monitor 阶段汇报
 *  （L3 常态、主发+抄送自留），字段集取 replayMail / watcherLanes /
 *  mailEnvelopeView 三处本地产出的交集。各消费文件的专属默认
 *  （watcherLanes 的 subject/digest/mid_seq 等）在调用处用 overrides 显式给出。 */
export function mailNode(atMs = 1_700_000_000_000, overrides: Partial<ReplayMailNode> = {}): ReplayMailNode {
  return {
    at_ms: atMs,
    message_id: `<m${atMs}@cerebellum>`,
    thread_id: 'run-x',
    in_reply_to: null,
    correlation_id: 'run-x',
    event: 'progress',
    category: 'progress',
    level: 3,
    level_declared: true,
    direction: 'out',
    deliveries: ['primary', 'cc_self'],
    from: 'cerebellum:inst1',
    from_name: '小脑监视',
    to: 'brain:main',
    to_name: 'brain',
    cc: [{ name: '小脑监视·自留', address: 'self' }],
    subject: '阶段性汇报',
    digest: '左夹爪抓取香蕉后放入白筐',
    mail: { event: 'progress', summary: '左夹爪抓取香蕉后放入白筐' },
    ...overrides,
  };
}
