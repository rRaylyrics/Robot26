# RAP V3 设备插件

[English](README.md) | 中文

继续使用统一扩展 registry 的 `kind=rap`、`rap-connection-v1`，清单只声明连接。
Desktop、RoboDojo、X2Real 各自一个清单和 id；能力、单位、坐标系、绑定及任务目录均
来自其 V3 Describe。共享客户端负责 Describe/Write/Read，运动统一经过平台网关。
SDK/ROS/Isaac 和机型驱动继续在远端 RAP 中，不装入平台，也不复制到设备插件。

正式部署可用 `CEREBELLUM_DEVICE_PROVIDERS_DIR` 指定宿主可信的清单目录。
把站点清单保存在版本目录之外，切换版本时沿用该目录。该变量未设置时仍读取本节示例中的仓库目录。

创建清单（先确保对应远端已运行 V3）：

```sh
python cerebellum/tools/install_rap_provider.py --backend desktop --id desktop2 \
  --address 192.0.2.132:50055 \
  --output cerebellum/plugins/device_providers/desktop2.json
python cerebellum/tools/install_rap_provider.py --backend robodojo --id robodojo \
  --address ROBODOJO_HOST:PORT \
  --output cerebellum/plugins/device_providers/robodojo.json
python cerebellum/tools/install_rap_provider.py --backend x2real --id x2real \
  --address X2REAL_HOST:PORT \
  --output cerebellum/plugins/device_providers/x2real.json
```

在现有扩展 profile 中增加相应 `{"kind":"rap","id":"desktop2"}`，保留原有其它条目，
重启后再由 System0 显式选中。相同 id 的用户持久连接优先；如迁移已有设备，先备份并
移走该 id 的持久行，再用同一个 id 安装清单并重新选中。不要改掉其它连接或清空 profile。
仓库不附带默认运行端点；上述命令也不会部署仿真、占 GPU 或创建任务。

从“已注册 RAP 机”移除连接时，先取消该设备的主从选择；任务执行期间不能移除。
普通用户连接从连接文件删除。清单提供的连接则在同一用户连接文件写入
`removed_provider_ids`，不修改清单或扩展 profile；刷新和重启都不会自动恢复这个 ID。
需要恢复时通过“添加”明确重新注册地址，得到用户连接，不继承旧 provider 的可信身份或选中状态。
如需恢复清单管理，先在停服备份后移走对应用户行及 `removed_provider_ids` 中该 ID，
重启并重新明确选中；不能用改地址让旧选中标记静默指向新设备。

生产平台设置 `CEREBELLUM_RAP_PROTOCOL=3`，拒绝回落到 v2。未配置的开发/迁移环境仍可
协商旧版本。需要调试原始能力时查看原生 `rap_capabilities`，不会把契约名或参数伪装成
另一种机型。Dense RTC replacement 没有 V3 契约，明确拒绝；普通有序 Write 保留。

## 多 endpoint 候选清单与诊断

另一会话/中央清单可能一次给出多个 endpoint。用 `cerebellum/tools/check_rap_registry.py` 先做纯
声明校验；它只读输入、打印脱敏诊断，**不安装、不选中、不探测设备、不写平台 data**：

```json
{"schema": 1, "endpoints": [
  "198.51.100.64:50120",
  {"id": "desktop2", "address": "192.0.2.132:50055",
   "label": "Desktop 2", "media_stream_base": "http://192.0.2.132:25938"},
  {"id": "x2real-lab", "address": "198.51.100.64:50120",
   "label": "X2Real lab", "role": "executor"}
]}
```

```sh
python cerebellum/tools/check_rap_registry.py --input endpoints.json
# 显式写出已接受项的 provider 清单（仍然需要 profile + System0 显式激活）：
python cerebellum/tools/check_rap_registry.py --input endpoints.json --output-dir /tmp/rap-manifests
```

裸地址会得到稳定的 `rap-<sha12>` id；对象项必须给 `id`（可复用于已有绑定）。同一批
重复 id、非 `host:port` 地址、TLS/token 字段会被拒绝并给出具体原因。命令退出码
`0` = 全部接受，`1` = 有拒绝项，`2` = 输入不可读/格式错误。写出的清单仍是
`schema=1/kind=rap/protocol=rap-connection-v1`，与实际 `Describe` 能力无关；不要
用清单伪造能力。

## 设备识别与归零能力

平台只按 Describe 的能力事实判可用，不按机型名分支：

- 执行端身份：`protocol_version` 为 `3`，有 `runtime_id` 和唯一设备/能力树。
- 轨迹/动作：左右臂各声明 `follow_trajectory`（或该机型原生 `move_eef`/`move_joints`）
  及 state；单位/坐标系/动作 layout 必须匹配已验证 contract。
- 相机：至少 `camera.front` 的 observation；WHEP 仅当声明了真实 WHEP 通道时才显示，
  空壳/图像占位不冒充 WHEP。
- 回位：按实际声明的 `return_home` 或已具备契约的关节控制投影能力，不凭机型名判断。
  X2Real 当前 G 实例已声明真实 home；其他部署须重新 Describe。
  SDK home、环境 reset 和关节全零含义不同，不能把 `environment.reset` 当作关节归零。
- 注册/激活失败必须保留旧有效选择、live endpoint 和 provider marker；错误里带具体
  Describe 原因，但不回显 token/带凭据 URL。

## 任务卡片与 System0 绑定

卡片只携带 System0 **引用**（`panel: "System0执行层"` 里的 `system0`/`gripper_reverse`/
`master_follow`），不携带 endpoint 快照。导入/加载时：

- 卡片指向当前已激活且校验通过的 provider、且没有执行配置变化：直接复用 live binding，
  不重新 Describe、不拆卸观察/命令数据面，provider fingerprint 原样保留。
- 卡片指向另一台设备，或要求改变夹爪极性等执行配置：走正常激活（Describe → 健康/
  能力门控 → 原子落盘，含 run/teleop/replay 占用锁）；失败保留旧选择并返回具体原因，
  不显示假就绪。同 id 只改夹爪时固定当前 scene，卡片漏写 scene 不会顺手换场景。
- 手改卡片夹带的 `motion_addr`/`snapshot` 等字段被忽略，不能把 live registry 覆盖成旧
  地址；System0 地址仍只在 `/system0/configure` 或设备清单中维护。
