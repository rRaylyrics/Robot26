# system_monitor

`system_monitor` 是一个基于 ROS 2 与 XR framework 的系统监控模块，用于周期采集主机资源状态并发布标准化监控消息。

当前版本支持：

- CPU 使用率与温度采集
- RAM 使用量采集
- ROM（磁盘）使用量采集
- `SystemReport` 周期发布
- `StatusCode` 告警发布（RAM/ROM 高占用）

> 详细设计见 `docs/design.md`，采集细节见 `docs/how.md`。

---

## 功能概览

- **实时采样**：通过 event loop 每 1 秒采样 CPU/RAM/ROM
- **监控上报**：发布系统资源报告到 `system_report` topic
- **健康状态上报**：当 RAM/ROM 使用率超过阈值（当前 90%）时发布告警码
- **模块化实现**：`interface` 抽象 + `implementation` 平台实现，便于后续扩展 GPU/ARM 等实现

---

## 架构说明

核心启动链路：

1. `main.cpp` 启动 `SystemMonitorApplication`
2. `SystemMonitorApplication::OnInitialized()` 注册 `ComputerMonitorEventLoopComponent`
3. 组件初始化后创建 publisher 与定时任务：
   - `SamplingTask`：采样任务
   - `SystemReportPublishEvent`：监控报告发布任务
   - `StatusCodePublishEvent`：状态码发布任务

目录结构：

```text
system_monitor/
├── include/
│   ├── data_struct/                 # 监控数据结构（CPUInfo/RAMInfo/ROMInfo）
│   ├── interface/                   # 抽象接口（MonitorBase / I*Monitor）
│   ├── implementation/              # 具体实现（x86 CPU / RAM / ROM）
│   ├── monitor_component/           # 事件循环组件
│   └── system_monitor_app.h         # Application 定义
├── src/
│   ├── interface/                   # 接口默认实现
│   ├── implementation/              # 平台采集实现
│   ├── monitor_component/           # 采样与发布调度
│   ├── system_monitor_app.cpp       # 应用装配
│   └── main.cpp                     # 入口
├── config/application.conf          # 运行配置
├── docs/                            # 设计与实现文档
└── test/                            # 单测
```

---

## 依赖

`package.xml` / `CMakeLists.txt` 当前依赖：

- `ament_cmake`
- `framework`
- `protocol`

系统运行依赖 Linux `/proc` 与 `/sys`（用于 CPU/RAM/温度采集）。

---

## 构建与运行

在 workspace 根目录执行：

```bash
# 构建
colcon build --packages-select system_monitor

# 加载环境
source install/setup.bash

# 运行
ros2 run system_monitor system_monitor
```

---

## 配置说明

配置文件：`config/application.conf`

关键配置项：

- `node_config.node_name`：节点名（默认 `system_monitor`）
- `log_config.log_level`：日志级别
- `log_config.enable_stdout`：是否输出到终端
- `log_config.enable_log_to_file`：是否写文件
- `ros_config.executor_thread_num`：executor 线程数

---

## 对外输出

### 1) SystemReport

由 `SystemReportPublishEvent()` 发布，当前填充字段：

- `cpu_load_percent`：平均 CPU 负载（总负载 / 核数）
- `core_temp_celsius`：CPU 温度（读取失败时可能为 -1）
- `memory_usage_mb`：已用内存（MB）
- `gpu_load_percent`：当前固定 `0.0`（GPU 未接入）

### 2) StatusCode

由 `StatusCodePublishEvent()` 发布：

- `domain = MONITOR`
- `unit = SYSTEM_MONITOR`
- `state_code = STATE_RUNNING`
- 告警码：
  - `RAM_HIGH_USAGE`（RAM > 90%）
  - `ROM_HIGH_USAGE`（ROM > 90%）

---

## 测试

启用测试构建：

```bash
colcon build --packages-select system_monitor --cmake-args -DBUILD_TEST=ON
source install/setup.bash
ctest --test-dir build/system_monitor
```

测试样例位于：

- `test/example/cpu_monitor_test.cpp`
- `test/example/ram_monitor_test.cpp`
- `test/example/rom_monitor_test.cpp`

---

## 已知限制

- 采样/发布周期当前硬编码为 1 秒，尚未配置化
- GPU 监控接口已预留，但未接入具体实现
- 当前 ROM 统计默认路径 `/`，未做多盘聚合
- `OnStop()` 当前未取消 `publisher_timer_`（可作为后续修复项）

---

## 开发建议

- 新增监控项时，优先遵循 `interface -> implementation -> component` 的三层模式
- 阈值建议逐步迁移到配置文件
- 对采集失败场景补充结构化日志，方便线上排障
