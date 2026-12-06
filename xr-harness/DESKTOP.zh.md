# Robot26 Windows 桌面操作台

双击 `Robot26.exe` 打开 Windows 原生窗口。XR Brain 和 Cerebellum 作为本机 Windows 进程运行。Windows OpenSSH 登录机器人 Linux 主机，由机器人主机通过 Docker 访问 EX001 官方 Client 容器。

## 一次性准备

1. 在 PowerShell 确认 `python --version` 为 3.12 或更新版本，并确认 `git --version` 和 `ssh -V` 可运行。使用 Windows 版工具并加入 PATH。分发包随附 Windows x64 版 Node 和 Corepack，将 `runtime/node/` 保留在 EXE 旁边即可。单独使用 EXE 时，需要在 PATH 中准备 Node 24.9+ 和 Corepack。构建时会按各组件锁定的版本调用 pnpm。
2. 用 Git 检出本项目的 `xr-harness-windows` 分支并保留 Git 元数据。将工作区内的 `xr-harness` 目录填入界面，例如 `D:\Robot26\xr-harness`。首次启动会创建本机 Python 虚拟环境并构建 XR Brain 与 Cerebellum。
3. 在 Windows PowerShell 用 `ssh -o BatchMode=yes ex001-team true` 验证登录，按现场情况填写 Windows 用户目录下的 `.ssh/config`、密钥和主机信任记录。SSH 用户需能在机器人主机上执行 `docker exec`。
4. 将发放包中的 `ex001_bridge.py`、`ex001_ssh.py` 和 `ex001/` 放到同一个官方 Client 容器内目录，例如 `/opt/robot26`。容器依赖厂商 `x2robot` SDK、Pillow 和官方 EX001 Client。界面里的容器名和部署目录使用现场实际值。

## 操作步骤

1. 在 **连接设置** 填写 SSH、容器、视觉模型、EX001 SDK、夹爪和赛方 Wall-X 信息。控制与只读凭据自动生成。**启动连接与 Harness** 会启动 Windows 本机 Harness，再启动 SSH 和容器侧桥接。首次构建详情写入 `%LOCALAPPDATA%/Robot26/harness.log`。
2. 在 **机器人监视** 查看正面、左腕、右腕，以及双臂实测位置、姿态和夹爪角度。过期和断线时清除旧画面。
3. 在 **叠衣预设** 填写比赛动作约束、分类依据及折形验收规则。启动时固定本轮预设和模式。
4. 在启用自主运动的连接中，填写整批任务描述、选择是否启用 **RTC**，点击 **启动整项任务**。**中止任务**用于终止本次自主任务。
5. 任务区显示 System 2 发布的步骤及证据摘要、发往容器的请求、Client 实际启动参数和停止回执。同步模式显示 `infer-type=sync` 和 `algorithm=sync`。RTC 显示 `infer-type=async`、`algorithm=training_time_rtc` 和 `camera-resize-width=448`。Client 内部可能按官方协议在高延迟时回退同步。界面显示脚本接收的参数，掩码替换密钥，地址查询串省略。[官方 Client 文档](https://x2robot.com/docs/quantax1pro/v1/model-development/wallx-api/client-run)

点击「保存设置」会把普通设置、预设和两个 API Key 保存到 `%LOCALAPPDATA%/Robot26/settings.json`。密钥由 Windows 为当前账户加密，重新打开 GUI 时会自动填入。要移除某个已存密钥，清空对应输入框后再点击「保存设置」。服务日志仅用于排查。运行时，视觉模型密钥和控制令牌经本机管道交给 Harness，赛方 Wall-X 密钥经 SSH 标准输入交给容器。

## 从源代码打包

在 Windows Python 装好 `Pillow` 和 `PyInstaller` 后运行 `powershell -ExecutionPolicy Bypass -File xr-harness/deploy/build_desktop.ps1`。输出位于 `xr-harness/var/desktop-native-release/Robot26.exe`。
