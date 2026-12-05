# 厂商源码快照来源（vendor/system_monitor/）

| 项 | 值 |
|---|---|
| 来源仓库 | 厂商 system_monitor |
| 许可 | 仓库内 `package.xml` 标注 MIT |

参考快照包含源码与消息契约。厂商内部 CI、构建镜像配置和依赖清单由厂商维护。

## .msg 契约来源

`msgs/*.msg` 记录厂商 ROS 2 消息契约
（`SystemReport` / `ProcessLoad` / `ProcessInfo` / `StorageCapacity` /
`MountPointInfo` / `MountPointList` / `DiskIoInfo` / `NetworkIoInfo` /
`StatusCode` / `UnitError`）。它们属于厂商 `protocol` 仓库，**不随
`vendor/system_monitor` 源码走**，故单独落盘做契约对照。

## 纪律

- `vendor/` 是**只读参考**，不参与构建、不修改；
- 升级时整体替换 + 更新本文件，不要在快照上打补丁。
