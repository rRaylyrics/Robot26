# progressinfo — 容器资源监控

本目录实现 **ContainerMonitorEventLoopComponent**，负责按 Docker 容器 / compose 服务维度采集资源与异常。

完整方案见：`docs/system_monitor.md` §4。

## 核心思路

- **容器为主**：Docker API 发现 + cgroup v2 计量
- **进程为辅**：容器超阈值时，下钻容器内 Top-N 进程
- **默认 5s 采样**：与 hwinfo 的 `ProcessLoad` 同级，后续由 `ContainerLoad` 替代

## 实施分期

| 阶段 | 内容 |
|------|------|
| P0 | Docker 发现 + cgroup CPU/内存 + ContainerLoad Topic |
| P1 | 阈值告警 + StatusCode + Metrics |
| P2 | OOM / 重启风暴 / unhealthy |
| P3 | 进程下钻 + 迁移 hwinfo ProcessMonitor |
