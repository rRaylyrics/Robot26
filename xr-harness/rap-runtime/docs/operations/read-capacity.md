# 公共读取共享与部署容量

本页适用于所有使用 RAP 公共 Runtime/CapabilityIO 的后端。三 RPC、能力契约、真实样本时间及机型原生 owner 保持原有语义。容量是进程资源配置，不是运动权限，也不是某个机型的最大连接数。

## 一次采样，多个订阅者

原生快照 Binding 共用公共分发器：同一个 handler、Binding digest、reset generation、完整 targets 和读取 options 只维护一个采样任务。读取频率与 max_age/max_skew 是订阅者自己的需求，不导致重复采样源。当前按完整有序 targets 分组，不将有交集的两组 targets 擅自拼成同步批次，也不合并不同提供方。

- 有实际读取需求时按订阅者频率采样，最高频率由当前能力声明约束；每个源只保留最新一帧，没有按读者数量复制的历史队列。
- 每个读者有独立的响应 sequence 和发送节奏。慢读者可以跳过中间快照，不拖住源或其他读者；没有等待读者时不做无用采样。
- ONCE 请求可以共享同一次进行中的采样；首条响应等待一次新读取，不把上一次已经结束的 ONCE 结果当成新采样。
- Sample 的时间、clock、来源、frame_id 及数据保持不变；响应包的发送时间另行生成。max_age/max_skew 仍逐订阅者校验，不能给旧数据重打源时间。
- 最后一个读者离开后取消采样任务并等待真实原生调用收尾，然后释放源名额/缓存。reset 排空旧采样并切换 generation，旧订阅结束，新订阅重新采样。

自定义 provider 只有实现了可合并、非消费性的 ONCE 快照时才设置 `Binding(..., shared_snapshot=True)`；默认不共享。音频、事件、逐物理步录像和含独立消费游标的读取继续使用原迭代器，不能因资源优化静默丢帧或改变原生采样副作用。此开关属于公共 Binding 接缝，不需要在公共层按机型名称分支。

## 容量按部署配置

启动时从有效 CPU 数（含可见 affinity/cgroup quota）与物理/cgroup 内存上限生成初始配置。自动值有上界，**不是硬件吞吐承诺或实时负载调节器**；GPU、网卡、SDK 线程归属和具体图像成本不能由 CPU 核数推断。配置在启动时确定，修改后按部署流程重启所属实例。

| 配置 | CLI / 环境变量 | 含义 |
|---|---|---|
| 数据订阅数 | `--read-max-subscribers` / `RAP_READ_MAX_SUBSCRIBERS` | 同时活跃的数据 Read，包括 ONCE 在途、共享和非共享的读者 |
| 共享源数 | `--read-max-sources` / `RAP_READ_MAX_SOURCES` | 不同快照请求的采样任务数；不能按客户端数量增加原生采集 |
| 应用缓冲预算 | `--read-buffer-mib` / `RAP_READ_BUFFER_MIB` | 公共分发器缓存与在途响应 protobuf 的合计字节预算，单位 MiB |
| 原生并发 | `--read-native-workers` / `RAP_READ_NATIVE_WORKERS` | 同时进入原生读取的数量；自动最多 4，仍遵循后端 owner，不为大机器盲目并发 SDK/渲染 |
| 执行查询额度 | `--read-operation-reserve` / `RAP_READ_OPERATION_RESERVE` | 独立的 operation Read 额度，默认 32，不与普通数据读者争同一额度 |
| 单帧发送超时 | `--read-send-timeout` / `RAP_READ_SEND_TIMEOUT` | 等待一个响应写入 gRPC 的最长秒数，默认 10；超时关闭该 Read，返回资源耗尽错误 |

前四项可取 `auto` 或正整数，其余为正值。Python 集成使用 `Runtime(..., read_capacity=ReadCapacity.resolve(...))`，与 CLI 同一实现。启动日志打印最终配置；`runtime.io.snapshots.statistics()` 提供源数、采样/分发数、缓存/发送的当前及峰值字节数供本机诊断，不新增业务 RPC。

自动数据订阅数为 CPU×32，并受内存配置约束，范围 32–512；自动共享源数为 CPU×4，同样受内存约束，范围 16–128。应用缓冲预算取内存上限的 1/32，范围 8–256 MiB。示例初始值：

| 有效配置 | 数据订阅 | 不同共享源 | 应用缓冲 | 原生读取并发 |
|---|---:|---:|---:|---:|
| 1 CPU / 128 MiB | 32 | 16 | 8 MiB | 1 |
| 4 CPU / 2 GiB | 128 | 16 | 64 MiB | 4 |
| 16 CPU / 16 GiB | 512 | 64 | 256 MiB | 4 |

显式配置不静默截断；更强机器可在测量后配置更多订阅、源和缓冲。更高订阅数不等于更高原生采样率，也不能突破网卡出站能力。

```sh
rap --adapter robodojo --bind 127.0.0.1:50055 \
  --read-max-subscribers 256 --read-max-sources 32 \
  --read-buffer-mib 128 --read-native-workers 4
```

## 有界发送与控制路径

应用缓冲预算约一半用于源的最新帧，其余用于在途响应；发送区保留一小部分给执行进度查询，查询可以借用空闲的数据发送预算。普通数据发送不能吃掉该保留量。超过订阅、共享源或字节预算时返回 `RESOURCE_EXHAUSTED`，不能无限分配内存、排队或伪造成功。gRPC 原有 16 MiB 消息限制仍有效，它与原先的 16 个 Read 名额不是一回事。

发送使用 gRPC 的[异步服务端 write API](https://grpc.github.io/grpc/python/grpc_asyncio.html#grpc.aio.ServicerContext.write)，对实际阻塞的发送设置超时；服务端释放订阅不代表客户端已经排空传输缓冲。应用预算不包含 gRPC C-core、OS socket、SDK/GPU 缓存或 provider 内部存储，仍需结合进程内存和出站带宽监控。

gRPC 总 RPC 额度随数据订阅上限增加，另为执行查询及 Describe/Write 留出名额。取消和 stop 继续走 Write，读取耗尽不增加运动权限或代替真实停止确认。图像负载不会占用执行查询的订阅额度；额外 SDK/网络成本仍以实际验收为准。

客户端可读取 gRPC 尾部元数据 `rap-error-reason`。普通订阅、源数和瞬时缓冲耗尽分别返回 `data_read_limit`、`read_source_limit`、`read_buffer_limit`，可有界退避。执行查询限额为 `operation_read_limit`，慢接收为 `read_send_timeout`，超大帧为 `read_frame_too_large`，重置为 `environment_reset`。它们都可能使用 `RESOURCE_EXHAUSTED`，应按原因选择下一步。旧服务可能没有元数据，平台仍兼容已知旧限额文案。

## 在部署机器上验证

下面的工具仅启动本机 loopback Mock，使用明确的合成字节和模拟采样耗时，不连接硬件、厂商 SDK 或已有服务。客户端和服务端位于同一 Python 进程，CPU 数字同时包含两端；不能直接当成远端真机容量。

```sh
python -m tools.benchmark_read_fanout --clients 64 --seconds 5
python -m tools.benchmark_read_fanout --clients 64 --seconds 5 --unshared
python -m tools.benchmark_read_fanout --clients 256 --seconds 5 \
  --max-subscribers 256 --buffer-mib 128
```

在同一机器、相同 payload/频率/采样耗时下比较 `backend_reads`、实际分发帧数、源数据年龄、CPU、Describe 延迟及缓冲峰值；不要在其他测试满载时比较。`--unshared` 只关闭这一个合成测试服务的共享，不修改生产默认配置。高频小状态、真实图像、慢网络和不同源数量分别测试，增加不同源数与增加同源读者是不同负载。

生产候选另核对真实源时间/epoch、状态、画面与媒体连续性，以及读取压力下的控制/取消收尾；真机动作仍按已有授权。平台自身已有共享观测池，本次公共运行时优化不会要求平台复制实现或提高现有准入额度。不同平台进程或电脑直接连接同一 RAP 时也能复用同源采样，但各自网络传输仍分别计费。
