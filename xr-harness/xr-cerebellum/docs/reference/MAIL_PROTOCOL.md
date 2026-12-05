# Mail Protocol (the embodied-stack inter-component mail system)

This is the **canonical, fixed** communication format + system for async messages
between embodied-stack components — cerebellum ↔ brain today, any component ↔ any
component tomorrow. One set of rules, one reference implementation. **All future
inter-component communication should reuse this envelope and this code**, not invent
a new one.

Reference implementation: [`platform/mail.py`](../../cerebellum/platform/mail.py)
(class `Mailer`). The name is historical (first user was cerebellum→brain); the
module is a **general** mail bus.

## Philosophy

- **Mail, not calls.** Async, non-interrupting. The sender drops a message and
  continues; the recipient reads it when it can. No blocking, no polling required of
  the recipient (it gets notified/threads the reply). This is what makes a resident
  cerebellum loop and a deliberative brain coexist without one stalling the other.
- **Threaded like real email.** Every mail has a `message_id`; a reply carries
  `in_reply_to` = the original's `message_id`. So a recipient always knows exactly
  which mail a reply answers.
- **Spool-always, POST-optional.** Every mail is appended to a jsonl outbox (always
  observable — the de-facto channel until a live endpoint exists). If a recipient URL
  is configured, the mail is also POSTed there. Send **never raises** (mail must not
  crash the sender).
- **One additive wire version.** New producers stamp `protocol: "xr-mail"` and
  `protocol_version: 1`. Receivers must continue accepting envelopes without those
  two fields while accepting only the versions they understand when metadata is
  present. This keeps old robots drainable during a rolling upgrade without letting
  a future schema be partially interpreted.

## Envelope (v1 — every new mail has these)

```
message_id   <this mail's unique id>                 # stamped by Mailer.send: <hex@cerebellum>
in_reply_to  <message_id being replied to, or null>  # threads the reply
thread_id    "<stable conversation key>"             # usually request/task id
correlation_id "<run/card/plan correlation>"         # optional cross-view key
protocol     "xr-mail"                               # v1 metadata, additive
protocol_version 1                                    # supported wire version
from         "<role>:<id>"                           # e.g. "cerebellum:inst1", "brain:agent-7"
to           "<role>:<id>"                           # the recipient
subject      "<human-readable summary>"
date         "<iso8601>"                             # stamped by Mailer.send
ts_unix_ms   <int>                                   # stamped by Mailer.send
event        "<message type>"                        # selects the body schema (see below)
# ── 2026-09 Monitor 规范扩展（v1 加法，四件套；缺席 = 老行为）──────────────
from_name    "<发件人昵称>"                            # optional, e.g. "小脑监视·一号机"
from_addr    "<发件人邮件通讯地址>"                     # optional, sender inbox URL
cc           [{"name","address"}]                    # optional 抄送列表
level        1 | 2 | 3                               # optional 显式优先级
... event-specific body fields ...
```

`from`/`to` use a `role:id` convention so addressing is uniform across components.
`Mailer.send` stamps/normalizes `message_id`, `thread_id`, `protocol`,
`protocol_version`, `date`, and `ts_unix_ms`; the **caller** sets `in_reply_to`,
`from`, `to`, `subject`, `event`, + the body. Existing callers may omit the new
metadata and are still accepted by the platform and XR-Agent inbox.

### 地址四件套（from_name / from_addr / cc / level，2026-09）

- **昵称 + 通讯地址**：`from` 保持 `role:id` 机器键不变；`from_name` 是给
  人看的昵称，`from_addr` 是发件人自己的收件口 URL（回信该往哪投）。`to_name`
  /`to_addr` 同位可选。老消费方完全不感知这些键；新消费方（UI、大脑提示
  词）用它们渲染真实邮件语义。
- **抄送（cc）**：`cc` 是 `[{"name","address"}]` 列表。被抄送方与主收件方
  在信封上明确分家——接收方可以据此自主决定「不是给我的主件我不必响应」。
  传输规则（Mailer 统一执行，详见 platform/mail.py）：
  - 地址等于发件方本机地址（或哨兵地址 `"self"`）的条目 → 落**自留信箱
    文件**（本地 jsonl，投递状态 `filed`）——本机消费者（如 watcher 按
    「最新邮件」组织判定上下文）不过网络直接读；
  - 其余地址 → 各发一次 best-effort POST（投递状态逐条记在 send 返回的
    `cc_status` 里；抄送失败永不抛、不进主 status）。
- **显式等级（level）**：三级语义两侧共享（发送方显式声明优先，缺省由
  接收方按事件类型推导）：`1` = 重要——必须唤醒大脑思考反馈；`2` = 留意；
  `3` = 常态——仅预先注入上下文（阶段汇报的缺省档）。发送方只能落 1/2/3
  （非法值整键丢弃，收件方按推导）。cerebellum mail.py 与 XR-Agent mail.ts
  用的是同一份数字—语义映射。

## Threading rule

A request mail has its own `message_id` (the sender generates it). The reply mail's
`in_reply_to` = the request's `message_id`. Match a reply to its request by
`reply.in_reply_to == request.message_id`. `thread_id` is the stable UI grouping
key; for a first request it normally equals its `message_id`, and a reply inherits
the request's thread. `correlation_id` may point at a task run, card, or plan when
one conversation spans several requests. Multi-hop threads can carry a `references`
list later (not needed yet).

## Transport

- **Outbox spool** (`--mail-outbox`, default `/tmp/cerebellum_mail.jsonl`): one JSON
  object per line, appended on every send. Always on, always observable. This IS the
  channel when no live recipient endpoint is configured (the current stub).
- **POST** (`--brain-url` / recipient URL): if set, each mail is also POSTed (JSON
  body) to that endpoint. This is the live transport, wired when the recipient has an
  inbox. Send failures are reported in the returned `status`, never raised. v1
  producers also send `Accept: application/json` and
  `X-XR-Mail-Protocol: xr-mail/1`; receivers should not require the header because
  legacy producers do not send it.

### Compatibility and validation

- `POST /mail` remains the single inbox. `event=long_memory_update` is validated by
  the brain-owned memory bridge; envelopes without protocol metadata remain valid.
- If `protocol` is present it must be `xr-mail`; if `protocol_version` is present it
  must be integer `1`. A mismatch is a `400` and must not touch the memory replica.
- Unknown event types are not silently treated as memory updates. The inbox returns a
  clear `400` while the outbox keeps the original line for diagnosis.
- Mail bodies are untrusted text. UI rendering must escape/cap inline summaries and
  keep a raw-envelope disclosure for audit; a mail claiming `complete` never itself
  authorizes motion.

## Event types (body schemas)

Each `event` selects a body schema. New message types = a new `event` value + its
body fields, reusing the same envelope + Mailer. Defined so far:

### `run_task` — brain → cerebellum (request; the cerebellum HTTP service `POST /run`)
The brain's `robot_run_task` tool POSTs to the cerebellum service (`platform/server.py`,
default `:5006` deployed and bare alike; the server speaks HTTPS whenever TLS certs
exist — plain HTTP only as the cert-less fallback). The service
acks `202 {task_id}` and runs VLA + watcher async; the
`task_result` reply arrives by mail at the brain inbox.
```
instruction  "<single task instruction>"        # or task[/detail]
task         "<overall goal?>"
detail       "<current L1 sub-goal?>"            # sent to the VLA when present
cycles       <int?>          # optional cycle budget (default 50)
instructions ["<L1 step>", ...]   # optional step list (WATCHER_CONTRACT §4.2); exclusive with instruction/detail
step_meta    [{expected_container?, scene_notes?, completion_conditions?}, ...]
             # optional, same length as instructions (exactly one entry for a single-instruction run);
             # stored on plan.json steps and passed to the judge, never interpreted by the platform
step_mail    <bool?>         # opt-in per-step task_step mail (§task_step)
memory_scope "<brain memory scope?>"
task_type    "<watcher judge task, default motion_monitor>"
run_mode     "joint" | "vla" | "watcher"       # default joint (unchanged behavior):
                                             #   joint   = VLA loop + watcher
                                             #   vla     = motion only, NO watcher process
                                             #             (the cerebellum's own mode-aware
                                             #             task_result is the only report)
                                             #   watcher = judging only, NO motion loop
                                             #             (the scene is only observed)
brain_url    "<caller brain mailbox URL>"  # xr-harness injects its own address in code
             # omitted/empty = no external POST; task_result remains in local outbox
brain_id     "<optional brain agent id, e.g. brain:main>"  # omitted/empty = empty
task_id      "<request message_id; the task_result in_reply_to will point here>"
```
The `task_id` (request `message_id`) is what the cerebellum's `task_result` reply's
`in_reply_to` points to. Single-motion: a `/run` while a task is running returns `409`.

### `task_result` — cerebellum → brain (reply; shipped)
```
event        "task_result"
instruction  "<echo>"
verdict      "complete" | "error" | "incomplete"   # success / failure / budget-exhausted
success      <bool>                                 # = (verdict == "complete")
report       "<final text summary>"                 # always triggered on terminal (see below)
reason       "<short reason>"
run_mode     "joint" | "vla" | "watcher"       # the run's mode (cerebellum reports echo it)
elapsed_s    <float>
stopped_by   "watcher" | "budget" | "terminate" | "vla_exit" | "cerebellum_fallback"
```
Sent on **every** terminal condition (verdict reached OR budget exhausted), so the
brain always gets a report. `report` is assembled from the watcher's in-memory state
(long-term + recent mid + recent judges) — no LLM call, so `_finalize` is a single POST
that reliably finishes before the cerebellum reaps the watcher.

In `run_mode=vla` there is no watcher at all: the cerebellum's own terminal mail
(`from: cerebellum:vla`, `stopped_by: "budget" | "terminate"`, `success: false`) is the
one and only report — its `report` text states plainly that no judge ran.

**Two feedback guarantees (so the brain is never blind between dispatch and result):**
1. **Startup confirmation (synchronous, not a mail):** `/run` does not return a blind
   `accepted`. It waits (bounded by `CEREBELLUM_STARTUP_TIMEOUT`, default 12s) for the VLA
   loop to initialize the `cerebellum_robot` bridge and emit `cycle_validated`, or exit
   (failed), and replies with `started` = true / false / null. The brain's
   `robot_run_task` surfaces this directly.
2. **Guaranteed terminal mail (exactly-once):** the watcher mails the rich `task_result`
   and writes a result-marker once its POST truly reaches the brain. If no marker appears
   (watcher crashed/killed before reporting), `platform/server.py`'s own fallback mails a
   minimal `task_result` with `stopped_by: "cerebellum_fallback"` — so the brain always
   hears back. The marker makes watcher + fallback mutually exclusive (no double-inject).

### `task_step` — cerebellum → brain (非终局逐步复核; shipped, opt-in)
```
event                   "task_step"
task_id                 "<request message_id (threads the reply)>"
instruction             "<echo>"
completed_step          <1-based int>
completed_instruction   "<the step just confirmed complete>"
next_step               <1-based int>
next_instruction        "<the step the sequencer hot-swapped to>"
total                   <int>
steps                   [<per-step ledger, same shape as task_result.steps>]
elapsed_s               <float>
watcher_type / watcher_scheme
```
Sent by a step-sequencer run (`/run` with `instructions[]`) whenever a step is
CONFIRMED complete and the sequencer advances — **non-terminal**, one per advance
(0 for the single-step case, N-1 for an N-step run; the last step's completion is
the terminal `task_result` as always). Opt-in via `/run step_mail: true`
(default off; `watch.log` still carries the `watcher_step_advance` event either way).
Fire-and-forget: delivery runs on a daemon thread and a failed POST only logs —
it never stalls or fails the motion run. The brain uses it as the parallel re-judge
trigger ("cerebellum moved on; verify the finished step now") and keeps the veto
(terminate / plan patch); it is NOT a terminal signal and never frees the brain's
in-flight dispatch slot.

### 长期记忆更新邮件（brain → cerebellum）

长期记忆由大脑唯一维护。大脑理解多封中期进度邮件、确认阶段性进展后，向小脑
`POST /mail` 发送：

```text
event             "long_memory_update"
message_id        "<unique@brain>"
from / to         "brain:<id>" / "cerebellum:platform"
protocol          "xr-mail"
protocol_version  1
thread_id         "memory:<stable-scope>"
correlation_id    "<task/run id or stable scope>"
memory_scope      "<stable L2/L3 task scope>"
text              "<full authoritative memory>"
task              "<optional L2/L3 goal>"
instructions      ["<optional L1/L2 plan step>", ...]
```

小脑全量替换只读副本并同步返回 `seq`。K3 和记忆 lane 无权改写，不发送
`tier=long`。诊断读取仍用 `GET /memory/long?scope=...`；旧写入口
`POST /memory/long` 返回 410。

### 中期记忆进度邮件（cerebellum → brain）

小脑只发送 `progress/tier=mid`，并携带 `memory_scope`、连续 `mid_seq`、当前
`instruction` 和事实性 `summary`。它是 L2/L3 长程任务执行叙述，不是长期记忆；
大脑决定何时把多封中期邮件综合为下一版权威长期记忆。

契约细节(scope 校验、竞态协议、跨子步持久、证据定级)见
`WATCHER_CONTRACT.md` §4.1.1。

## Task-card references (optional body fields)

Task-result, progress, and step messages may carry the following additive fields
when a platform run came from a task card:

```text
card_id       "tc-<16 lowercase hex>"
operator_id   "<operator whitelist id>"
round         <display round number>
```

They do not alter execution semantics. The platform groups messages by
`thread_id`/`correlation_id` and displays these references as chips in the mail
stream, so an operator can move from a result card to the corresponding task card
without parsing free-form `subject` text. Older mails fall back to `task_id`,
`in_reply_to`, and `message_id` for grouping.

### `monitor_alert` — cerebellum Monitor → brain (重要邮件; shipped 2026-09)
```
event        "monitor_alert"
level        1                                   # 重要——按三级规范应唤醒大脑思考
task_id      "<request message_id>"
instruction  "<echo（被监视的任务指令）>"
memory_scope "<中期 scope>"
mid_seq      <int>                               # 触发观察所属的中期段号
summary      "<该段中期观察全文>"
alerts       [{"rule": "<命中的监视规则>", "note": "<命中理由一句，可空>"}]
```
Monitor 监视进程的**监视规则命中件**（监视方案建制见 WATCHER_CONTRACT §Monitor
方案）：阶段观察文本里发现用户特殊关注的场景（如「看到小兔子出
现」），立即按重要等级发邮件给主收件（大脑），并抄送自己进 run 自留信箱
（watcher 下一段判定上下文的最新证据）。同一中期段多条规则命中合并一封
（`alerts` 按规则序）；同一规则按 `alert_cooldown_s`（缺省 60s）冷却去
重——冷却期内的命中整段在阶段汇报里可见，但不重复发重要件（被抑制的命中
不刷新时钟，过了冷却期再脏还会再报）。是否命中由模型「宁缺毋滥」：规则未
给出明确证据时不报。

### Future (same envelope, not built yet)
- `anomaly` — non-terminal problem the brain should know about.
- component↔component messages beyond brain/cerebellum（抄送四件套的地址与
  传输底座已备好）。

## Reference implementation (`platform/mail.py` `Mailer`)

```python
from mail import Mailer
m = Mailer(outbox="/tmp/cerebellum_mail.jsonl", brain_url=None)   # brain_url=None -> spool only
res = m.send({
    "in_reply_to": request_message_id,   # None for a new thread
    "from": "cerebellum:inst1", "to": "brain:agent-7",
    "subject": "Re: task: ...",
    "event": "task_result",
    "card_id": "tc-0123456789abcdef",  # optional UI/audit reference
    "verdict": "complete", "success": True, "report": "...",
})
# res = {"status": "spooled"|"sent"|"<error>", "mail": <stamped mail>}
```

## How to add a new message type

1. Pick an `event` name + define its body fields (add a section above).
2. Send it with `Mailer.send` — reuse the envelope; only the body differs.
3. No code change to `Mailer` itself (it stamps the envelope and transports any dict).

## 回放与审计（F12 Mails 轨道）

回看侧把本 run 的邮件往来画成时间轴轨道（Watcher 轨下方）：一封邮件一个节点，
位置 = 信封 `ts_unix_ms`，等级与类别二维编码，点开按真实邮件形态展开完整信封。
两源合成同一节点——outbox 切片（本机发出，主通道已 spool）与 run 自留信箱
`<run>/monitor_inbox.jsonl`（本机作为被抄送方收到），按 `message_id` 归并投递
事实（`deliveries`）而不是重复成两点；归属过滤按 `task_id`/`correlation_id`/
`thread_id`/`in_reply_to` 任一命中本 run。轨道的呈现规则见
`WATCHER_CONTRACT.md` §4.3。

## 直播收发两箱（`GET /mails`，WebUI「Watcher 监控」的邮件两栏）

控制台的实时侧不做「一栏流水」，而是按**邮件的方向**分两栏，与回放 Mails 轨道
同一份节点投影（`platform/mail_view.py`，复用 `replay_timeline._mail_node`）：

- **发件箱（`out`）**= 从具身平台发出的每一封：outbox spool
  （`CEREBELLUM_MAIL_OUTBOX`）一行一封装，`Mailer.send` 每次必写；
  `deliveries` 恒含 `primary`，`direction` 恒为 `out`。
- **收件箱（`in`）**= 具身平台收到的每一封，两条**真实投递路径**的并集：
  节点持久信箱 `<MAILBOX_ROOT>/{new,cur}`（外部 `POST /mail` 落盘，
  `deliveries=["node_in"]`）与 run 自留信箱 `<run>/monitor_inbox.jsonl`
  （`cc` 命中本机哨兵 `self` 时 `Mailer` 就地落盘，
  `deliveries=["cc_self"]`）；两路的 `direction` 都是 `in`——**方向由投递路径
  定，不由发件人猜**（自留信箱里的件 `from` 仍是 `cerebellum:*`，按信封发件人
  推导会把它错标成发出）。

`scope=run` 只收关联键命中 `task_id` 的件（自留信箱本身按 run 分文件），
`scope=all` 收本机全账（outbox 全量 + 节点信箱 + 全部 run 的自留信箱，逐文件增量
缓存）。单栏下发上限 `LANE_CAP=120` 封（最近优先），**上限不是静默截断**：
`sources.{out,in}` 分别带 `matched`/`listed`/`omitted`，前端照实写「更早 N 封未
加载」。节点形状与回放完全同构，所以卡片组件、等级/类别词表、详情面板直播与回放
两侧共用一份，不养第二份投影。

请求带 `task_id` 时每个节点恒带 `in_view_run`（这封属于查看中的 run 吗）——
`scope=all` 下两栏混着同机其它 run 的邮件，卡片据此打「其它任务 · <thread_id>」戳，
一眼分得清；归属判定复用回放的 `_mail_belongs_to_run`，前端不重写一份。

`node_in` 只由本接口产出：回放包的数据源里没有「外部投递给本机」这一路
（包内只有 outbox 切片与 run 自留信箱）。词表 `MAIL_DELIVERIES` 在
`replay_timeline` 单点登记，两侧不各说各话。

## Current status

- Shipped: 地址四件套（from_name/from_addr/cc/level 加法，2026-09 Monitor 规范；
  cerebellum `mail.py` 与 XR-Agent `mail.ts` 共用同一份语义）、抄送自留信箱
  （cc=本机地址/`self` 哨兵 → 本地 jsonl 落件、watcher 直读）、
  `monitor_alert`（Monitor→大脑 重要件，level=1）， `task_result` (cerebellum→brain, watcher-sent + cerebellum-fallback),
  `progress/tier=mid` (watcher→brain,携带 `memory_scope`/`mid_seq`/`instruction`),
  `task_step` (cerebellum→brain, per confirmed step advance, opt-in `step_mail`),
  长期记忆更新邮件(brain→cerebellum `POST /mail` event=`long_memory_update`),
  spool + live POST transport,
  threading, and the brain→cerebellum `run_task` request side (the `robot_run_task` tool →
  `POST /run`, with synchronous startup confirmation).

## Related

Infrastructure evolution (in the xr-harness super-repo): the current spool + direct-POST
transport is planned to grow into a unified mail plugin (durable per-node mailbox +
inbox + outbox-retry, cloned-and-wrapped from open-source mail implementations) that any
harness or service module installs to become a mail node on this envelope — see
`../../../xr-harness-mail-stalwart-reference.md` (architecture reference, Draft v0.1) and
`../../../xr-harness-mail-stalwart-review.md` (review against this protocol + plugin P0 plan).
