# 影子 Watcher 样板（plugins/shadow_watchers/）

[English](README.md) | 中文

这是一个**独立命名空间**，不属于上层的遥测插件装载器：这里没有顶层
`plugin.yaml`，`plugins.discover()` 不会扫描或执行它。默认完全关闭。

启用需要一个显式部署 profile。两种入口，优先级明确：

```bash
# 统一扩展 profile：设置后是唯一选择入口，旧变量被忽略
CEREBELLUM_EXTENSION_PROFILE='{"schema":1,"extensions":[{"kind":"shadow-watcher","id":"demo_system0_observer"}]}'

# 旧入口：仅在统一 profile 未设置时生效
CEREBELLUM_SHADOW_WATCHER_PROFILE=plugins/shadow_watchers/profiles/demo.json
```

相对路径以 cerebellum 安装根解析（裸机 = 仓库 `cerebellum/`，镜像 =
`/opt/xr-cerebellum/`）；部署也可以传可信绝对路径。未设置任何 profile 时服务不
import 本包、不起线程、端点返回 `{ok:true,plugins:[]}`。统一 registry 只读读取本
命名空间的 `manifest.json` 做 id 校验，不进入遥测装载器。

## 契约

`GET /api/v1/shadow-watchers` 始终 200：

```json
{"ok": true, "plugins": [{
  "id": "demo_system0_observer", "label": "System0 只读观测样板",
  "version": "0.1.0", "status": "running",
  "latest_evidence": {"observed_at_ms": 0, "run_id": null,
                      "source": "system0:state", "summary": "..."}
}], "profile_error": "optional"}
```

- `status`: `idle` | `running` | `unavailable` | `error`。
- 无真实/新鲜 System0 状态：`unavailable` + `latest_evidence:null`，不伪造证据。
- GET 只读已启动服务上次采样结果；未启动（包括只设置了 profile 还没走启动路径）
  时返回空列表，不构造服务、不触发采样、不产生动作。
- 采样线程只在 `start_background_services` 启动；`stop` 清理快照并取消在飞子进程，
  之后再次启动会重新采样，上一轮迟到的写入会被世代号丢弃。

## Profile 与新增插件

Profile（`profiles/demo.json`）：

```json
{"schema": 1, "sample_interval_s": 10,
 "plugins": [{"id": "demo_system0_observer", "label": "System0 只读观测样板"}]}
```

新增同类受信任插件**不需要改核心表**：在 `shadow_watchers/<id>/` 放包，再加
一条 profile 条目即可。目录名必须等于 `id`。

这里的「受信任」是安全边界：evaluator 与本服务同用户、同文件系统权限运行，进程
隔离只用于限制崩溃、超时和输出，不是权限沙箱。只能放入评审过的本地包，不能把
任意第三方代码当作不可信输入。

macOS spawn 的残留信任模型同样如此：bootstrap 是平台仓库内的固定字符串，profile
只能选择受信任包和入口，不能替换 bootstrap、命令解释器或 shell；spawn 时只传最小
env，bootstrap 在 exec 前关闭宿主 fd，因此插件拿不到宿主的业务管道/套接字/日志 fd。
但 evaluator 仍以服务用户身份运行，能主动打开该用户可读的文件、发信号或访问网络；
这些不属于本组件的隔离承诺。要更强隔离需外层容器/沙箱，而不是这里。

`<id>/manifest.json`：

```json
{"schema": 1, "id": "demo_system0_observer", "version": "0.1.0",
 "kind": "shadow-watcher-evaluator", "protocol": "stdin-json-v1",
 "entry": "evaluator.py", "timeout_ms": 800}
```

显式拒绝并给出 `profile_error` 诊断：profile/manifest schema 不兼容、kind /
protocol 不匹配、重复 id、与遥测插件重名、非法 id、`..`/绝对路径、包或入口
越界、入口不是包内单个 `.py`、超时越界。单个坏条目只丢弃该条目，其余插件
继续工作；profile 级错误不会阻止平台启动。

## 执行边界

- 平台用既有只读 `_system0_deps(selected)["get_state"]`（`GetState`）取一份
  新鲜状态，过滤后只把关节数、末端维数、busy、backend、状态时间戳、观测时间
  和当前 run id 经 JSON stdin 交给子进程；不传设备句柄、地址、秘密或动作通道。
- 子进程：`python -I -B <包内 evaluator.py>`，最小环境、`cwd=插件包`、有界
  `timeout_ms`（100–5000ms）；stdin 为平台构造的 ≤16KiB JSON。
- macOS 宿主（5006 实机）不经过 `subprocess.Popen` 的 fork-before-exec：实机
  崩溃证据是父进程多线程 gRPC 状态下 fork 子进程，libsystem_c 报
  `crashed on child side of fork pre-exec`、libdispatch 报递归加锁。macOS 因此
  改用 `os.posix_spawn(..., setsid=True)` 建独立会话/进程组；由于该 API 没有
  cwd 参数，先 exec 一段平台自带、常量内容、不可由 profile 注入的极薄
  bootstrap，由它在 exec evaluator 前 `chdir` 到插件包、关闭除 stdin/stdout/
  stderr 外的所有继承 fd，再 `execve` `python -I -B <entry>`。不设置全局
  `GRPC_*` fork 环境变量，不关闭 gRPC 线程，不走 shell。Linux/其它平台保留
  现有 `Popen(start_new_session=True)` 路径。
- stdout 上限 64KiB、stderr 上限 4KiB，按二进制流并行读取；stdout/stderr 任一
  超限、超时或读管道异常都立即杀整个进程组并回收。stdout 必须是严格 UTF-8 的
  单个 JSON 对象，否则只把该插件置为 `error`。
- stderr 只用于限流，不回显到 API，避免泄露宿主路径或秘密；非零退出只报告
  退出码。
- 时间戳、run id、source 由平台服务写入，子进程输出只贡献 `summary`；因此
  不能把旧证据标成新证据或伪造来源。
- evaluator 失败/超时/非法输出 → 该插件 `status:error` + 脱敏 `error`，其他
  插件与平台不受影响；单个插件的启动或 I/O 异常也不会外溢到同轮其他插件。

## 无真实设备的验证

```bash
# 1) 只验证 profile/端点接线（不接触实机）
curl -s http://127.0.0.1:5006/api/v1/shadow-watchers

# 2) 有真机时看证据来源与新鲜度
CEREBELLUM_SHADOW_WATCHER_PROFILE=plugins/shadow_watchers/profiles/demo.json \
  python -m client serve --host 127.0.0.1 --port 5006
# latest_evidence.source 必须是 system0:state；observed_at_ms 是本次采样时间，
# 不是缓存时间。设备不可达时保持 unavailable/null。
```

不启动运动 run、不写 stop 哨兵、不改变权威状态；这是只读影子观测。
