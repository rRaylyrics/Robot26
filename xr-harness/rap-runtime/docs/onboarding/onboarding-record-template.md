# RAP v3 新实例部署记录（模板）

> 复制到本次批准的私有部署证据目录；此模板不是实际部署通过证明，也不要把它改成同名“报告已完成”。空白和未提供都填 `unknown`，不抄默认数值充当事实。凭据、私密遥测与原始截图不入版本库。

## 1. 身份与所有权

| 项目 | 实际填写 |
|---|---|
| 日期/操作窗口与时区 | unknown |
| 操作者/审批者/会话ID（非秘密） | unknown |
| 指定 worker / host 的非秘密标识 | unknown |
| RAP source commit / branch / package 来源 | unknown |
| 预期 adapter / runtime_id / loopback bind | unknown |
| 原生机型 / asset / end_effector | unknown |
| 原生项目/任务/slot（适用时） | unknown |
| 既有控制服务/负责人，哪些不得操作 | unknown |
| 本次新输出目录 / 独占 worker 或资源条件 | unknown |
| 厂商环境/SDK/ROS/media 来源与 revision | unknown |
| 预计只读 RPC/采集范围 | unknown |

## 2. 配置差异核对（旧参考 → 新实例）

逐项从真实配置核对，不等价就记录并说明所需变更，不要填“ compatible ”。涉及 token 的文件只记录身份、owner、权限与路径，不记录 token。

| 项目 | 旧参考（可空） | 新实例 | 结果/证据 |
|---|---|---|---|
| RAP source / dependency revision |  |  |  |
| 原生 model/asset/end-effector/固件 |  |  |  |
| control/motion/observation endpoint |  |  |  |
| native task/project/slot |  |  |  |
| ROS SDK state/camera source |  |  |  |
| desktop safety JSON nonsecret diff + SHA256 |  |  |  |
| 设备/joint/axis/dimension/schema |  |  |  |
| joint/EEF/camera frames |  |  |  |
| gripper command/feedback units 与方向 |  |  |  |
| `home`、reset、initial/neutral pose 来源 |  |  |  |
| 标定身份/native_signature/task/TCP transforms |  |  |  |
| contract URI/digest/binding_digest |  |  |  |
| resources、dependencies、owner authority |  |  |  |
| worker/GPU/ports/output 分配 |  |  |  |
| media/WHEP server/path/signals/UDP |  |  |  |
| 需重新生成的 evidence/到期时间 |  |  |  |

## 3. `preflight_readonly.py --config` 可执行 JSON

这是意图配置，不是完整 safety driver JSON。它只检查下列**明确填写的非秘密事实**；未知不要省略成过绿，应保留成 open blocker。对应引用见 `docs/onboarding/preflight-examples.md`。

```json
{
  "runtime_id": "REPLACE_EXPECTED_RUNTIME_ID",
  "protocol_version": "3",
  "expect_all_read_only": true,
  "expect_healthy": true,
  "expect_capabilities": {
    "arm1.state": {"reference_frame": "REPLACE_FROM_NATIVE_SPEC"},
    "camera.front.rgb": {"encoding": "jpeg"}
  }
}
```

`joint_count` 可在设备 `semantics` 声明并按 Device 值比较。同一 input/output 中的单位不自动提升为语义真值。`expect_healthy` 检查 Describe 当时健康；脚本不读真实状态/图片，不证明物理设备、frame 校准或媒体解码。healthy 为 false 时如实报告，不通过改 expectation 绕过。

## 4. 包含状态/单位/补测列的验收清单

| 项目 | 状态（untested/passed/failed/blocked） | 真实证据/未测范围/后续owner |
|---|---|---|
| CLI `--help`、源码 SHA/依赖/主机参数确认 | untested |  |
| 预检 + 当前 describe snapshot 导出 | untested |  |
| `rap-contracts check --description` | untested |  |
| preflight 符合非秘密 identity/unit/frame 配置 | untested |  |
| Describe 所有能力只读，execution.control=false | untested |  |
| 各真实 native state/图像/depth Read 与解码（单独记录 skipped） | untested |  |
| 时钟/source/age/skew/step driven 不发生读取推进（适用后端） | untested |  |
| zero vs home vs reset/initial pose 的来源与实际反馈 | untested |  |
| WHEP 信号、实际视频 track/解码（无配置标识 not_applicable） | untested |  |
| 平台 observation endpoint 配置与卡片导入/加载 | untested |  |
| 相机读取 conformance suite 与本地 evidence（仅有适用套件） | untested |  |
| 有授权的 reset / home / action / stop（本首次任务默认 **不做**） | untested |  |
| 平台其他消费者不需要本团队脑补的第四 RPC | untested |  |

## 5. 网络/平台登记

| 类型 | 实际地址/来源 | 实测状态 | 消费者/范围 |
|---|---|---|---|
| RAP gRPC `--bind` |  |  |  |
| 厂商 SDK/control/motion endpoint |  |  |  |
| 相机 RGB/depth（三 RPC Read） |  |  |  |
| WHEP/media endpoint |  |  |  |
| platform observation endpoint | **unknown；没有默认自动生成** |  |  |
| Test Tool HTTP（仅调试界面） |  |  |  |

平台注册记录：提交方、平台名称、脱敏配置索引、实际 platform discovery HTTP 状态、错误原文、Read 证据索引和卡片导入/加载结果。没有这些不可填“平台注册通过”。失败不要贴认证 response 或私密截图。

## 6. 原始结果与会话使用

- 原始命令、请求次数、开始/结束、实际 stdout/stderr 与报告路径：unknown。
- 每项执行的未测/失败、是否跳过、人工/上级求助：unknown。
- 外部模型会话：session ID、模型、token input/output/cache、retry、tools、wall time 和 source：**未提供则 unknown**。
- 共享原生引擎/控制/媒体复用，独占 RAP reader，GPU/进程变更清单：unknown。

旧实验报告仅是案例索引；新部署链接自己的固定版本、实例和验证记录。仅当任务明确沿用某个实验时填写该方案的样本、阶段和用量字段，不把历史实验门禁作为通用部署条件。

## 7. 回退与实际处置

- 本次创建进程/容器/卷/文件的准确所有者与关闭次序：unknown。
- 是否需要恢复原控制服务、由谁负责：unknown。默认不停止本就运行的服务。
- 是否有保留配置/日志/录像/未知目录已确认：unknown。
- 回退发生时间、结果与仍需保持的 blocker：unknown。
- 任何曾执行物理动作后的现场恢复/确认：unknown；不能声称进程退出即为 physical rollback。
