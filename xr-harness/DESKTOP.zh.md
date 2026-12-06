# Robot26 Windows 桌面操作台

双击 `Robot26.exe` 打开 Windows 原生窗口。XR Harness 在同一台笔记本的 WSL2 中运行，通过 SSH 和 Docker 访问 EX001 官方 Client 容器。

## 一次性准备

1. 在 PowerShell 运行 `wsl --list --verbose`。若尚无 WSL2 发行版，在管理员 PowerShell 运行 `wsl --install -d Ubuntu-24.04`，按提示初始化系统。打包好的窗口可以在 Windows 上直接运行。
2. 在 WSL 安装 Python 3.12+、Python venv、Node 24.9+、pnpm 以及 XR Brain 原生构建工具，并检出本分支。界面默认路径为 `/mnt/d/Robot26/xr-harness`。如遇脚本换行、执行位或链接问题，在 WSL 的 Linux 文件系统内检出，将目录填入界面。[XR Harness 安装依赖](DEPLOY.md)
3. 用 `ssh -o BatchMode=yes ex001-team true` 验证 WSL 能登录机器人主机。将 `ex001-team` 换成实际 SSH 别名。SSH 用户需能在机器人主机上执行 `docker exec`。
4. 将发放包中的 `ex001_bridge.py`、`ex001_ssh.py` 和 `ex001/` 放到同一个官方 Client 容器内目录，例如 `/opt/robot26`。容器依赖厂商 `x2robot` SDK、Pillow 和官方 EX001 Client。界面里的容器名和部署目录使用现场实际值。

## 操作步骤

1. 在 **连接设置** 填写 SSH、容器、视觉模型、EX001 SDK、夹爪和赛方 Wall-X 信息。控制与只读凭据自动生成。**启动连接与 Harness** 会从笔记本启动 SSH、容器侧桥接和 WSL 内的 Harness。首次构建详情写入 `%LOCALAPPDATA%/Robot26/harness.log`。
2. 在 **机器人监视** 查看正面、左腕、右腕，以及双臂实测位置、姿态和夹爪角度。过期和断线时清除旧画面。
3. 在 **叠衣预设** 填写比赛动作约束、分类依据及折形验收规则。启动时固定本轮预设和模式。
4. 在启用自主运动的连接中，填写整批任务描述、选择是否启用 **RTC**，点击 **启动整项任务**。**中止任务**用于终止本次自主任务。
5. 任务区显示 System 2 发布的步骤及证据摘要、发往容器的请求、Client 实际启动参数和停止回执。同步模式显示 `infer-type=sync` 和 `algorithm=sync`。RTC 显示 `infer-type=async`、`algorithm=training_time_rtc` 和 `camera-resize-width=448`。Client 内部可能按官方协议在高延迟时回退同步。界面显示脚本接收的参数，掩码替换密钥，地址查询串省略。[官方 Client 文档](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)

点击「保存设置」会把普通设置、预设和两个 API Key 保存到 `%LOCALAPPDATA%/Robot26/settings.json`。密钥由 Windows 为当前账户加密，重新打开 GUI 时会自动填入。要移除某个已存密钥，清空对应输入框后再点击「保存设置」。服务日志仅用于排查。运行时，视觉模型密钥和控制令牌写入 WSL 服务的私有配置，赛方 Wall-X 密钥经 SSH 标准输入交给容器。

自主任务默认关闭 Wall-X 服务端 Agent。官方 Client 按文档启动，利用 API 省略 `use_agent` 时的裸 VLA 默认行为。同步与 RTC 均使用这一默认行为，小组 System 2 继续在笔记本上负责拆解和验收。[Wall-X API 入参](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/api-usage-instruction)

## 从源代码打包

在 Windows Python 装好 `Pillow` 和 `PyInstaller` 后运行 `powershell -ExecutionPolicy Bypass -File xr-harness/deploy/build_desktop.ps1`。输出位于 `xr-harness/var/desktop-release/Robot26.exe`。
