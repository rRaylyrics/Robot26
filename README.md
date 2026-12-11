# Wall-X 同步 Harness 示例

`harness_example.py` 按现场推理教程第五章第 1–8 节整理。它转发上游 metadata 和每轮观测，校验并返回完整的双臂动作。官方 Client 负责采集和执行。

## 启动

在笔记本上用 Python 3.10 或更新版本安装依赖。运行脚本前，在项目根目录的 `.env` 中填入 `WALLX_API_KEY`。如果当前终端也设置了 `WALLX_API_KEY`，脚本优先使用终端里的值。如现场下发了独立推理地址，在终端设置 `WALLX_ENDPOINT`。监听地址和端口默认是 `0.0.0.0:8001`，可用 `HARNESS_HOST` 和 `HARNESS_PORT` 调整。

在项目根目录的 `.env` 中填入 `QWEN_API_KEY`。Client 的 `--instruction` 是初始任务。每条连接收到首轮观测时，Harness 用 `qwen3.8-flash` 生成一个子任务，终端的 `subtask_plan` 记录包含 Wall-X 指令、完成条件和候选余令。

千问拆解和验收在后台运行。每次验收独立请求，比较当前子任务第一块动作发送前的画面和最新动作块执行后的画面。两组观测各提供可用的正面及左右腕画面，验收使用子任务指令、完成条件和画面。当前验收结果未返回时，Wall-X 可以继续处理后续观测。千问同一时间只验收一轮，下一轮取最新观测。终端的 `subtask_judgment` 显示判定依据、起点和最新画面的观测编号，以及动作块编号。

确认完成时采用候选余令，没有余令时结束会话。确认失败时保留当前未完成任务，让同一个拆解模块结合失败指令、原因、对应的相机证据及最新观测，生成下一条指令、完成条件和候选余令。推进中继续当前指令。遇到 `uncertain` 或过期的完成与失败判定时，先保持，再用同一个子任务起点和更新的画面复查。复查和确认失败后的重新规划都没有次数上限。

初始拆解和子任务交接期间，Harness 用回传的实测位置及姿态锁定双臂目标。夹爪沿用最后一块正常动作的末帧目标，首次启动使用实测值。每次返回 32 帧恒定目标，直到新指令就绪且旧版 Wall-X 响应已排空。待发旧动作块会被丢弃。恒定目标的真机保持效果仍需实测。

```powershell
python -m pip install -r requirements.txt
python harness_example.py
```

每次启动会在项目的 `logs/` 下生成一个 UTF-8 JSONL 文件，终端会显示完整路径。同一次启动下的 Client 连接用 `session_id` 区分。日志记录观测编号和相机来源、千问规划和验收、Wall-X 请求与丢弃的旧响应，以及 Harness 成功交给 WebSocket 的 32 帧动作。可用 `client_reply_sent` 的 `kind` 区分正常动作（`motion`）、保持动作（`hold`）和 Wall-X 错误回复（`api_error`）。

验收判定为 `complete` 或 `failed` 时，实际送验的前后相机画面按原格式保存到 JSONL 同级的 `<日志文件名去掉扩展名>-frames/`。对应的 `subtask_judgment` 记录在 `frames` 中列出画面来源及相对路径，例如 `after.front` 表示验收时的正面相机画面。需要复核的旧结果也会保存，日志中的 `stale: true` 表示判定返回时已有更新的动作块发出。鉴权信息不写入日志。

机器人端按教程第四章的 Quanta X1 Pro 同步示例运行官方 `start_ex001.sh`，将 `--model-address` 设为 `ws://<笔记本可达的IP>:8001`。参照第五章第 8 节设置 `public_v2` 和 `normalization=provided`，将赛方 API Key 留在笔记本。现场的 G/H 夹爪选项按实物配置。结束时按教程先停止 Client 推理，再退出 Harness。

## 可选的快速视觉验收

直接运行 `python harness_example.py` 时，千问负责规划和完整验收。接入 Jev-Vision-2B 本地推理或云端分类 API 时，将自己的适配函数传给 `serve_harness(decision_backend=decide)`。千问继续负责规划、重规划和完整复核。

```python
from harness_example import serve_harness
from my_decision_adapter import decide

serve_harness(decision_backend=decide)
```

`decide(request)` 接收 [DecisionRequest](process_observation/decision.py)：

- `context` 是 JSON 字符串，包含子任务指令、完成条件、观测编号和可用的双臂实测位姿及夹爪数据。
- `question` 是验收问题。`options` 按 `complete`、`running`、`failed`、`uncertain` 的顺序提供选项 ID 和描述。如果模型使用 A–D，适配函数负责映射回这些 ID。
- `images` 按送验顺序提供带 `before.*` 或 `after.*` 标签的 JPEG 字节。返回值是按上述四个 ID 索引、总和约为 1 的概率字典。每个调用使用有限超时。后端可被不同 Client 会话并发调用。

快速层先发一张最新画面。抓取、穿绳和打结优先尝试腕部相机，其余任务优先尝试正面。低置信度或 `uncertain` 会在可用时补充同视角的起点画面和第二视角，合计最多四张。快速图像长边最多 640 像素。完整复核继续使用原始前后画面。

快速层只允许最高概率至少 0.8 的 `running` 继续执行。每次快速判断等待期间最多再发一块动作，连续三次快速判为推进中后进入完整复核。快速层返回其他状态、缺少可读画面、适配调用失败或概率不合法时，先保持姿态，再用更新观测进入千问复核。只有完整复核能确认完成、推进到下一子任务或触发失败重规划。快速判定的来源、耗时和概率写入 `subtask_fast_judgment`，完成和失败的原图仍由完整验收记录归档。

## 参考资料

- 官方接入资料包括 [Wallx API + 推理教程](<docs/赛事资料/Wallx API + 推理教程.pdf>) 和 [量子一号 Pro 推理录制与三路相机](<docs/赛事资料/产品组 量子一号Pro 推理录制与三路相机.pdf>)。
- 官方赛事资料包括 [选手手册](docs/赛事资料/ENGI-X_2026_选手手册.pdf)、[原子动作参考](docs/赛事资料/自变量-原子动作参考.xlsx)和[难度系数答复](<docs/赛事资料/回复：【工成狮队】关于黑客松产品赛道确定难度系数的一些问题.pdf>)。
- 小组资料包括 [A 榜评测集](<docs/赛事资料/工成狮队 评测集（A 榜）.pdf>)和本分支的 [EX001 同步 Harness 架构](docs/架构设计/EX001同步Harness架构.md)。
