# 公共维护与开发工具

[English](README.md) | 中文

这里的命令服务公共协议、契约、声明或跨后端 policy。从仓库根目录、安装好 RAP 的开发环境运行 `python tools/<name>.py --help`。根目录不保留后端专用命令的兼容副本。

| 文件 | 职责 |
|---|---|
| `check_repository_layout.py` | 检查全部源码文件都有职责说明，并检查机型配置/工具及测试归属 |
| `benchmark_read_fanout.py` | `python -m tools.benchmark_read_fanout` 启动独立 loopback 合成服务，对比共享/独立采样与部署容量；不连接实际设备 |
| `describe_snapshot.py` | 仅 Describe 归档原始 JSON 与 SHA256 清单，拒绝覆盖 |
| `preflight_readonly.py` | 离线对比归档声明与明确的实例、能力、单位等预期 |
| `inspect_declarations.py` | 在线只读声明视图或明确的 Mock 示例 |
| `generate_proto.py` | 从公开 RAP proto 重建消息和 gRPC 绑定；无 help，运行即生成 |
| `policy_config_template.py` | 读取声明，生成不可直接执行的标定模板 |
| `portable_dual_arm_policy.py` | 固定公共契约的跨后端示例；默认只读，`--execute` 才写入 |
| `verify_debug.py` | 只读核验 Test Tool HTTP→RAP 发现和读取 |
| `build_map_catalog.py` | 从保存的 v3 Describe 导出 RoboDojo Map |

## 专用工具位置

- RoboDojo：`python -m rap.adapters.robodojo.tools.probe`、`verify_public_model`、`verify_camera_group`、`dual_arm_demo`；[入口](../rap/adapters/robodojo/README.zh.md)。

`verify_readonly` 不发动作；RTC、双臂示例、原生 bundle probe 和 probe 的 `--exercise` 有写入/物理步语义，不能当连通探针。具体授权与验证边界见对应命令。
