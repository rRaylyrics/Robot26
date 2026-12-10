# Wall-X 同步 Harness 示例

`harness_example.py` 按现场推理教程第五章第 1–8 节整理。它转发上游 metadata 和每轮观测，校验并返回完整的双臂动作。官方 Client 负责采集和执行。

## 启动

在笔记本上用 Python 3.10 或更新版本安装依赖。运行脚本前，在项目根目录的 `.env` 中填入 `WALLX_API_KEY`。如果当前终端也设置了 `WALLX_API_KEY`，脚本优先使用终端里的值。如现场下发了独立推理地址，在终端设置 `WALLX_ENDPOINT`。监听地址和端口默认是 `0.0.0.0:8001`，可用 `HARNESS_HOST` 和 `HARNESS_PORT` 调整。

在项目根目录的 `.env` 中填入 `QWEN_API_KEY`。Client 的 `--instruction` 是初始任务。每条连接收到首轮观测时，Harness 用 `qwen3.8-flash` 生成一个子任务，终端的 `subtask_plan` 记录包含 Wall-X 指令、完成条件和候选余令。后续观测沿用同一个子任务指令，候选余令暂时只显示。测试完当前子任务后按官方流程停止 Client。

```powershell
python -m pip install -r requirements.txt
python harness_example.py
```

机器人端按教程第四章的 Quanta X1 Pro 同步示例运行官方 `start_ex001.sh`，将 `--model-address` 设为 `ws://<笔记本可达的IP>:8001`。参照第五章第 8 节设置 `public_v2` 和 `normalization=provided`，将赛方 API Key 留在笔记本。现场的 G/H 夹爪选项按实物配置。结束时按教程先停止 Client 推理，再退出 Harness。

## 参考资料

- 官方接入资料包括 [Wallx API + 推理教程](<docs/赛事资料/Wallx API + 推理教程.pdf>) 和 [量子一号 Pro 推理录制与三路相机](<docs/赛事资料/产品组 量子一号Pro 推理录制与三路相机.pdf>)。
- 官方赛事资料包括 [选手手册](docs/赛事资料/ENGI-X_2026_选手手册.pdf)、[原子动作参考](docs/赛事资料/自变量-原子动作参考.xlsx)和[难度系数答复](<docs/赛事资料/回复：【工成狮队】关于黑客松产品赛道确定难度系数的一些问题.pdf>)。
- 小组资料包括 [A 榜评测集](<docs/赛事资料/工成狮队 评测集（A 榜）.pdf>)和本分支的 [EX001 同步 Harness 架构](docs/架构设计/EX001同步Harness架构.md)。
