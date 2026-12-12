# EX001 MCP

这份初始提交保留了小组在 2026-12-12 使用的直连 SDK 版 MCP 核心代码。已移除默认 SSH 地址和密码。官方 Client 会话管理尚未实现。

## 本地验证

在项目根目录使用 Python 3.12 和 PowerShell。离线测试只做 MCP 握手和列举工具。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tests\smoke_stdio.py
```

注册 stdio MCP 时，command 使用本项目 .venv/Scripts/python.exe 的绝对路径，args 传入 server/ex001_mcp.py 的绝对路径。真机连接从进程环境读取 EX001_SSH_HOST、EX001_SSH_PASSWORD，可用 EX001_SSH_USER 覆盖默认账号 xr。Bridge 默认地址为机器人侧 127.0.0.1:5810。不要把凭据写入仓库。

## 机器人侧

bridge/ex001_bridge.py 在官方容器内访问 x2robot SDK。deploy/install_robot.sh 只供机器人宿主机部署，依赖已安装的 /opt/xr/runtime/ex001-sdk 和现有容器配置，会重启 Bridge。离线验证无需部署。现有 enter_control 可能触发回零，release_control 可能导致机械臂下垂。hold 未实现抢占。

## 开发顺序

1. Phase 1 由 MCP 异步启动官方 Client，追踪本次会话，发送 SIGINT 并核实退出。默认省略 --home-on-stop。
2. 验证双向原位接管、夹持保持和单一运动控制权。进程退出与物理停稳分别确认。
3. 旁路采集三路图像与状态，测量 Agent 从观察到停稳的总延迟。
4. 优化 SDK 双臂与批量操作。先验证毛巾首次对折后的接管，再扩展其他 Demo。

本机 docs/赛事资料/ 保存现场推理教程、录制指南、原子动作表、A 榜评测集和选手手册，未纳入版本控制。
