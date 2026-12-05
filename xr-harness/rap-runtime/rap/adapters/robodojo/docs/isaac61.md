# Isaac Sim 6.1

这是独立迁移环境，不覆盖 5.1。RAP 协议、动作预算与 TCP 定义不变；回放不能跨 Isaac 版本恢复。

## 固定版本

- 官方 RoboDojo：`f57e1633ffed59761bc8e568cfe7530c4b33381c`，只读。
- 迁移参考：RoboDojo PR #74，`538f838b2be45889e02eae50665e9b9f47d4880e`。
- Isaac Sim：`6.1.0.0`；Python：3.12。
- IsaacLab：`afca7b09d60d8beb9c1cb28b43066499940b969b`，独立依赖副本采用 PR 的 6.1 API/Kit 变更。
- cuRobo：`d17b54ce32cba095c0b000c4c58777075d11de0e`，保持当前官方 RoboDojo 的子模块版本。

IsaacLab 依赖补丁保存在 [rap/adapters/robodojo/deploy/isaac61/isaaclab.patch](../deploy/isaac61/isaaclab.patch)，来源为上述 PR 的 `compatibility/isaac61/isaaclab61.patch`。仅应用到独立的 IsaacLab 依赖副本，不能修改官方 RoboDojo checkout 内的子模块：

```bash
# RAP 仓库根目录；ISAACLAB61 是上述固定提交的独立干净副本。
export ISAACLAB61=/srv/IsaacLab-isaac61
git -C "$ISAACLAB61" apply --check "$PWD/rap/adapters/robodojo/deploy/isaac61/isaaclab.patch"
git -C "$ISAACLAB61" apply "$PWD/rap/adapters/robodojo/deploy/isaac61/isaaclab.patch"
```

补丁及被修改的 IsaacLab 文件沿用 NVIDIA Isaac Lab 的 BSD-3-Clause 许可证；不要改用未经验证的依赖 HEAD。现有 Dockerfile 的默认基础环境仍是 5.1，本次验收是 Linux 普通进程部署。

## 代码边界

`rap/adapters/robodojo/isaac61/` 保存适配模块与来源清单。Worker 在加载仿真模块前按 Isaac 版本选择导入目录。仅 6.1 使用该目录；未变化的任务、布局、机械臂、观测和奖励判断继续从官方源码加载。

官方目录不打补丁、不写文件。可复用的基类在 RAP 私有命名空间加载并继承，不修改原类、已加载的官方模块或全局 SDK 对象。不同 Isaac 版本使用独立 Python 环境与依赖目录。

`ROBODOJO_PYTHON` 指向 Isaac 6.1 环境；`RAP_MEDIA_PYTHON` 指向安装完整 OpenCV/FFmpeg 的独立 CPU 环境。6.1 自带的 OpenCV 不含 FFmpeg，不能用于录像关键帧解码；不要覆盖仿真环境的 OpenCV。未设置 `RAP_MEDIA_PYTHON` 时保留原来使用 worker Python 的行为。

资产中的 cuRobo 配置可能包含作者机器的绝对路径；6.1 适配器从当前配置所在目录解析 URDF 和 mesh，不写回资产文件。

## 启动已准备好的环境

前提：Python 3.12 的 Isaac 6.1 环境中已安装上述 IsaacLab/cuRobo 和 RoboDojo 所需依赖，`pip check` 通过；系统提供 NVIDIA 驱动、CUDA 运行库及 FFmpeg。以下命令不是从零安装 Isaac 的脚本。

```bash
# 在 RAP 仓库根目录执行，路径按实际环境填写。
export ROBODOJO_ROOT=/srv/RoboDojo-official-f57e163
export ROBODOJO_PYTHON=/srv/venvs/isaac61/bin/python
export ROBODOJO_EXPERIENCE="$ISAACLAB61/apps/isaaclab.python.headless.rendering.kit"
export RAP_MEDIA_PYTHON=/srv/venvs/rap-media/bin/python
export CUDA_VISIBLE_DEVICES=0
export OMNI_KIT_ACCEPT_EULA=YES
export ACCEPT_EULA=Y

# 只在独立 CPU 环境安装 RAP 的完整 OpenCV，不能安装到 Isaac 环境。
"$RAP_MEDIA_PYTHON" -m pip install -e '.[robodojo]'
"$RAP_MEDIA_PYTHON" -m rap.server --adapter robodojo \
  --bind 127.0.0.1:50055 --device cuda:0 --task stack_blocks \
  --layout-seed 0 --output /srv/rap-output/worker-1
```

每实例使用独立 output、HOME、缓存和端口。`output/kit` 放本地大容量盘，可用软链接；不要复用 5.1 Kit 缓存或让多个进程共享可写缓存。每个 worker 只使用分配给它的一张 GPU。

首次只读验收时，在启动命令中加 `--read-only`。启动后用 `python -m rap.adapters.robodojo.tools.probe --address <实际地址> --report <新报告>` 检查声明及采样。

## 行为差异与验收

6.1 移除了旧 particle-cloth，布料使用 surface-deformable，参数和来源见 `isaac61/NOTICE` 及 `surface_cloth61.py`。这不是 5.1 的数值等价实现，不混合两种版本的评分作为同一评测基线。每个进程只运行一个环境。

迁移需实际验证：GPU/RTX 初始化、Describe、三路 RGBD、标定、无副作用的读取、连续 reset 后重力、关节控制、EEF 规划和执行，以及自动/手动录像与状态逐帧对齐。离线 Python 测试和第三方 PR 的验收记录不能代替目标机器上的物理测试。多进程部署还需检查单卡双实例的显存与系统内存。

2026-11-06 已在 RTX 5090 / 驱动 595.112.07 验收，摘要见 the adapter documentation：

- 284 项离线测试通过，2 项跳过。
- 专用新回合：首次启动及连续两次 reset 后，抬高 12 cm 的方块均正常落回桌面。
- 关节动作和 EEF 规划执行通过；EEF 请求上移 3 mm，实测 2.99994 mm，位置误差约 0.075 mm。
- 三路 25 fps 自动录像的 10/30 帧分别与状态逐帧对应，手动录像通过。
- 四卡八实例的 Describe、三路 RGBD、State 流和只读步数/评分不变通过；八套 MCP 各发现 18 个工具并读取三路图像，已有 DSH 未重启。

没有调用模型跑完整任务，未验收布料、八实例同时执行动作的吞吐或 6.1 Docker 镜像。完整原始报告、日志与录像保存在部署目录的 `native/isaac61/`。
