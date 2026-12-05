# 平台开发与验收工具

[English](README.md) | 中文

本目录收纳原仓库根目录 `tools/` 的平台辅助工具。以下命令均从仓库根目录运行，使用已安装 `requirements-platform.txt` 及测试依赖的 Python 环境。

| 入口 | 用途 |
|---|---|
| `install_rap_provider.py` | 生成经过校验的 RAP provider 清单；不启停 runtime、不选机、不运动 |
| `check_rap_registry.py` | 校验多设备连接配置；默认不写文件、不连接机器人 |
| `bench_watcher_runner.py`、`eval_causal_replay.py`、`xr_causal_observe.py` | 基于归档数据的 Watcher 评测与历史观察；需要相应外部数据/模型配置 |
| `acceptance/` | 录像审计、离线回放、隔离 Mock 验收及相关测试；带日期的报告是历史记录 |

查看配置工具参数：

```sh
python cerebellum/tools/install_rap_provider.py --help
python cerebellum/tools/check_rap_registry.py --help
```

运行工具回归测试：

```sh
PYTHONPATH=cerebellum:cerebellum/platform:cerebellum/robot/src \
  python -m pytest -q cerebellum/tools
```

官方 Watcher benchmark reader 另行提供；缺失时对应测试会跳过。真实模型评测需要显式选择归档数据与模型，不属于普通单元测试。旧 `acceptance/mock_task.py` 已随平台内的 RAP v2 快照退役；当前联调连接独立、固定版本的 RAP，平台不携带模拟硬件 Runtime。

RoboVerse 的合成 RAP Describe 样本保存在 `cerebellum/platform/tests/fixtures/roboverse/`，由平台能力发现测试直接使用。
