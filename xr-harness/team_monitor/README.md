# EX001 笔记本只读监控

页面显示 EX001 官方 SDK 的正面与双腕 RGB、双臂实测末端位姿、参考坐标系和夹爪角度。经官方 Client 桥接服务读取时，也显示当前或最近一次 Client 会话及停机确认。页面根据最早传感器样本计算观测年龄，过期、SDK 读取失败或笔记本连接断开时隐藏图像与实测值。客户端用新的样本自动恢复显示。

比赛操作入口见[原生 Windows 操作台](../DESKTOP.zh.md)。本页适用于在笔记本上单独联调相机、机械臂和桥接状态。会话信息用于查看 Client 运行和停机确认，当前桥接未回传 RTC 实际生效模式或回退事件。

## 在笔记本运行

先按部署指南在笔记本启动 `ex001_ssh.py laptop`，确认机器人侧的官方 Client 容器中已启动桥接。在第二个终端进入同一台笔记本上的 `xr-harness/`，将 `XR_EX001_MONITOR_TOKEN` 设置为与容器一致的只读令牌。[小组部署指南](../../docs/架构设计/EX001-XR-Harness小组Agent.md)

```sh
python3 -m team_monitor
```

浏览器打开 [EX001 监视页](http://127.0.0.1:18765/)。监视程序默认通过笔记本的 `127.0.0.1:8765` 向机器人发起只读请求。可用 `--client-port` 指定本地接入端口，或用 `--port` 修改页面监听端口。机器人与笔记本的时钟应保持同步，页面据此计算观测年龄。

若正在单独联调 SDK，可在已安装厂商 `x2robot` SDK 和 Pillow 的环境中使用 `python3 -m team_monitor --server EX001_SDK_ADDRESS` 直接检查传感器。头部和双腕图像需为可解码的 JPEG 或 PNG。

## 离线验证

```sh
python -m unittest team_monitor.test_monitor -v
```

测试覆盖桥接读接口、三路图像与双臂值、旧样本过期、SDK 或桥接中断以及恢复。真机上的 SDK 时序、取样负载和 SSH 路径需要现场核对。
