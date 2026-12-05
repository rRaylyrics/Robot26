# 端到端部署全新设备流程

> 本文描述从零开始部署一台全新设备到 RAP V3 平台的完整端到端流程。如果你只需要部署已有支持的机型实例，[deploy-existing.md](deploy-existing.md) 更精简；本文是全景视角。

## 流程总览

```
┌─────────────┐    ┌─────────────┐    ┌─────────────┐    ┌─────────────┐    ┌─────────────┐
│  1. 环境准备  │───→│  2. 代码接入  │───→│  3. 声明对账  │───→│  4. 只读验收  │───→│  5. 写能力验收 │
└─────────────┘    └─────────────┘    └─────────────┘    └─────────────┘    └──────┬──────┘
                                                                                     │
┌─────────────┐    ┌─────────────┐    ┌─────────────┐    ┌─────────────┐           │
│  9. 持续维护  │←──│  8. 平台注册  │←──│  7. 证据归档  │←──│  6. 媒体验收  │←──────────┘
└─────────────┘    └─────────────┘    └─────────────┘    └─────────────┘
```

## 1. 环境准备

### 1.1 硬件与网络

| 项目 | 要求 |
|---|---|
| 设备 | 物理机器人或仿真环境已就绪 |
| 网络 | 设备与 RAP 服务主机网络可达 |
| GPU | 仿真机型需要独立 GPU 分配（如适用） |
| 端口 | 空闲端口用于 RAP gRPC 服务 |

### 1.2 软件环境

```bash
# RAP 服务环境
python3.11 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev,conformance]'

# 验证安装
rap --help
python tools/describe_snapshot.py --help
rap-contracts check
python -m pytest -q
```

### 1.3 厂商依赖

按[当前目录发现流程](deploy-existing.md#1-从当前源码选择适配器)选择适配器，从其 README 进入目标机型的原生安装说明。按实际要求配置厂商 SDK、控制器、仿真器和资产。需要独立原生 worker 的后端分别准备 RAP 服务环境和 worker 环境。

## 2. 代码接入

### 2.1 判断接入类型

当前适配器已支持所需原生接口时，按[已有实例部署](deploy-existing.md)配置新的 endpoint、实例或标定。原生布局、SDK 或动作语义需要新增实现时，按[新机型接入](add-machine.md)继续，并读取对应适配器的开发说明。

### 2.2 创建适配器代码

```
rap/adapters/<platform>/
  adapter.py                 # connect/lifecycle、Runtime batch 接口
  profiles.py                # 设备定义/输入输出 schema 注册
  <machine>.py 或 machines/  # 机型差异、发现、显式转换
  driver/                    # SDK/ROS/native transport
```

**核心接口**：`rap/io.py:Binding(capability, read=..., write=..., finish=...)`

### 2.3 机型发现

- 用所选适配器的原生发现接口核查身份、资产、关节、工具和任务。
- 只注册与实测原生接口匹配的机型。身份未知时报告缺项。

## 3. 声明对账

### 3.1 四方对账表

完成真值/实现/声明/文档四方对账：

| 项目 | 必须明确 |
|---|---|
| 结构 | `instance_id/type/parent_id`、稳定 identity |
| 位置 | m/cm/mm 显式转换点；pose 原点物理点、frame 轴、矩阵约定 |
| 关节/工具 | 原生关节顺序名、rad/degree、方向及限位 |
| 夹爪 | command open/closed 端点，反馈驱动位置与实际 opening 分开 |
| 时间 | sample/arrival/command/native tick/wall 的用途和来源 |
| 完成/失效 | commands_sent ≠ target_reached；partial execution、断连/取消 |
| 二进制 | encoding/media type、块大小、drain 与 cancellation |
| 验证 | suite、正负例、证据适用条件/期限 |

### 3.2 禁止的等价关系

- `joints_pos==0`、`home`、`environment.reset`、`target_pose` 为单位四元数是四个独立事实，不能互相推导
- 仅 `target_pose` 使用位置米 + XYZW 四元数；关节反馈可为空或真实全零，不能拿它判定 home/reset
- Startup 不应发零/回位来"校准"或刷新 timestamp
- 不能从另一台机型猜关节数、夹爪单位或 home

### 3.3 MAP 检查

在声明能力前，先检查是否已有可复用的公共契约：

```bash
python tools/describe_snapshot.py --address <endpoint> --output <新目录>/capture
rap-contracts check --description <新目录>/capture/describe.json
```

详见 [capability-governance.md](capability-governance.md)。

## 4. 只读验收

### 4.1 启动只读实例

```bash
rap --adapter <platform> --read-only \
  --runtime-id <实例ID> --bind 127.0.0.1:<空闲端口> \
  [平台特定参数...]
```

**默认绑定 loopback**，确认运行所有权后再开放。

### 4.2 导出声明

```bash
python tools/describe_snapshot.py --address 127.0.0.1:<端口> \
  --expected-runtime-id <实例ID> --output <新目录>/archive
rap-contracts check --description <新目录>/archive/describe.json
```

### 4.3 静态预检

```bash
python tools/preflight_readonly.py \
  --config <脱敏部署检查表>.json \
  --describe <新目录>/archive/describe.json \
  --output <新目录>/preflight.json
```

### 4.4 实际读取验证

对每个声明的 native `Read` 单独读取：
- 成功解码
- 检查空样本、图像字节、时钟、采集时间、新鲜度
- 对按步推进的仿真，按后端语义验证读取前后的回合身份和原生计数。

### 4.5 平台特定验证

从选中的适配器 README 进入其原生探测说明，按该机型的 Read 方式验证真实样本、时钟、帧和单位。

## 5. 写能力验收

### 5.1 前提

- 只读验收全部通过
- 独有 worker（不与其他写入者共享）
- 真实 SDK handler 可用

### 5.2 验收方法

用真实 SDK handler 的 before/after 原生反馈证明：
- 写入前读取原生状态
- 执行写入
- 写入后读取原生状态确认变化
- 验证完成判定（target_reached / no_progress / terminal）

**授权说明**：沿用会话已有的真实设备测试授权，不按每一步重复审批。新增或越界的物理动作需明确对象与范围，不能从文档案例取得授权。

### 5.3 禁止事项

- Mock、fake handler 或静态 Describe 只作开发回归
- 写入连接/object 存活本身未证明到位
- 不得重发未知结果的动作

## 6. 媒体验收

### 6.1 RGB/JPEG

- 每路相机单独读取
- 检查图像字节、分辨率、编码格式
- 验证帧时间和新鲜度

### 6.2 WHEP/WebRTC

只有以下条件全部满足才声明可用：
1. 媒体链接、传输/编码配置正确
2. 信令通道可达
3. UDP 端口可达
4. 浏览器 `RTCPeerConnection` 实际收到 track
5. 画面内容与源帧一致
6. 帧时间连续

**未做浏览器验证的标 `untested`。**

### 6.3 相机聚合

如果声明了 `cam.rgb`，可运行相机 conformance suite：

```bash
rap-conformance-camera --address ... --instance-id cam --capability rgb --output <新文件>
```

六项全过且有正负例才为该相机读取范围报告。

## 7. 证据归档

### 7.1 证据内容

每次验证记录：
- commit SHA
- 实际带入参数
- 环境非秘密配置摘要
- native revision
- 命令开始/结束时间
- stdout/stderr 引用与报告文件
- 执行者/会话
- 成功和失败

### 7.2 证据目录

```
.rap/unified-experiment/   # gitignored，私密
  ├── YYYY-MM-DD-<内容>.json
  └── ...
```

### 7.3 证据规则

- 遇到失败就记录 failed 和具体指标/exception
- 不重新写 pass report
- 旧报告有效且 binding 如初只在明示条件下可用
- 新 commit/标定/依赖/控制器/媒体配置改变，重新验证

## 8. 平台注册

### 8.1 注册前提

- 所有当前明示写门槛均满足
- 指定 worker/runtime/机型/原生身份已与运行方确认
- 部署记录、完整 Describe、必要的只读探测及失败日志已保存

### 8.2 注册内容

向平台提供：
- 真正版本（RAP commit SHA）
- 只读地址
- 能力发现信息（Describe digest）
- 脱敏配置
- verification 报告
- 限制和未测项清单

### 8.3 注意事项

- RAP 没有独立的"platform registration RPC"
- 平台发现 provider 具体字段由该外部平台提供
- 浏览器 Test Tool `--address` 仅仅是连接，不是注册成功
- 开放本地只读端口给平台属于网络变更，需要可信网络和负责人批准

## 9. 持续维护

### 9.1 契约迁移

当上游公共 MAP 出现新契约时：

```bash
rap-contracts plan --catalogue <catalogue>.json \
  --description <archive>/describe.json \
  --instance-id <设备ID> --capability <能力名> \
  --contract <候选PublicContract.json> \
  --parameters <显式新参数.json> > migration-report.json
```

详见 [capability-governance.md](capability-governance.md) §5。

### 9.2 证据刷新

以下条件变化时须重新验证：
- 固件升级
- 重新标定
- 换夹爪/末端
- 驱动变更
- 环境变化（仿真器版本、容器重启、镜像升级）

### 9.3 回退

- 仅退出本次新建的 RAP 进程
- 保留报告/录像/配置
- 恢复原本属于你的启动文件
- 不要删输出/校准、动其他进程
- 发生过动作时不能承诺回退撤销物理状态
