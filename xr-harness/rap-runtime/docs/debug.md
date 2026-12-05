# RAP v3 Test Tool

安装本分支的 `rap-runtime` 后，无需前端构建：

```bash
rap-debug --host 127.0.0.1 --port 2890 --address <RAP主机:端口> --data .rap/debug-v3
```

浏览器打开 `http://127.0.0.1:2890/`。如果工作台部署在远程主机，可将下方的 `rap-host.example` 换成自己的 SSH 主机地址，执行转发后打开 `http://127.0.0.1:12890/`。

```bash
ssh -N -L 12890:127.0.0.1:2890 user@rap-host.example
```

连接地址由 Test Tool 所在机器访问。未提供 `--address` 时可在页面添加地址；地址簿与请求审计保存在 `--data` 目录。

本工具使用当前协议的三个 RPC，不兼容旧 RAP v2。`catalog.py` 从 protobuf 描述符生成接口表；
设备层级只取 Describe 的 `parent_id`，读写方向只取 `definition.access`，不依赖设备种类。
没有能力的关节仅作为结构节点展示。Schema、contract_id、dependencies、resources 原样可查。

## 操作

- **Describe**：读取完整设备、能力及声明；页面连接时自动发现，不会自动执行动作。
- **Write**：勾选一个或多个写能力，用一个消息的 targets 表达同步批次。默认使用 Schema 参数表单；高级编辑器使用消息数组；单次写入就是一条消息，多条需保持同 request_id、sequence 从 1 递增。每次提交发送数组后半关闭输入，反馈持续到终态。最多 100 条输入，不提供手工追加未结束输入的交互控件。
- **Read**：勾选读能力，选择 ONCE 或 CONTINUOUS。`options` 按能力声明填写。状态、相机、深度和音频均由设备能力入口读取；选择“执行管理”则填写 request_id 或 operation_id，通过协议 Read.operation 查询；跨处理器的多目标限制由服务端检查。
- **相机组**：Tree 的 `cam` 节点下选择 `rgb`，一次 Read 在预览区显示三路源相机图像；各子相机仍可单独读取。
- **相机实时预览**：顶部独立监看区从 Describe 列出已声明的 `rgb_stream` / `rgb` 能力。连接成功后默认开启预览，优先选择相机组的视频流能力；先以 ONCE Read 取得地址，再按左腕、前视（居中）、右腕顺序并排播放。选择单个相机则只显示一路。选择 `cam.rgb` 或叶子 `rgb` 时使用 5 Hz CONTINUOUS Read，最长 900 秒，到期可手动重连。页面内记住每个服务的手动停止选择，刷新 Describe 不重新开启；点击开始预览可恢复，重新加载页面默认开启。
- 预览期间可编辑或执行 Write，也可发起普通 Read。停止预览仅取消该预览的 Read / 视频连接，不取消动作；切换预览源、服务或离开页面会清理旧连接。超过 3 秒未收到新帧会标记画面陈旧；正常播放时不显示逐帧计数，三路独立预览不保证帧同步。视频预览不推进仿真。
- 视频地址必须能从浏览器访问，且源服务需允许当前页面的 CORS 来源。内嵌播放器支持带 Content-Length 的 HTTP MJPEG，以及声明为 WHEP 的 WebRTC 视频。WebRTC 还需要浏览器到媒体服务的 ICE 路径可达。如果所有视频连接均失败且同一节点声明了 `rgb`，自动切换到 2 Hz 的备用图像预览。
- **二进制**：Write 使用 protobuf JSON 的 Base64 `data` 与 `encoding`；音频模板来自声明。Read 显示 PNG/JPEG，并提供二进制下载。工具不播放 PCM，也不解码深度。
- **管理能力**：环境 reset、recording 和 robot.stop/plan 也是设备上的能力卡，不增加专用 RPC。

参数表单由 `definition.input` / `read_options` 生成，支持字符串、数字、布尔值、枚举、定长/可变数组、嵌套对象、动态字段和 oneOf/anyOf 分支。必填项、声明范围和数组长度显示在字段旁；可选项只有勾选“填写”后才发送，取消勾选即移除。数值/布尔目标未声明默认值时保持空白，用户显式填写后才能提交。服务端仍执行完整 JSON Schema 和业务校验，前端编辑器不冒充完整 2020-12 校验器（不解析外部 $ref 等未使用词汇）。

二进制输入可选择本地文件，自动编码为 protobuf JSON 的 Base64；单文件对应当前目标的一块数据，遵守能力 max_chunk_bytes。
勾选更多目标会保留已有参数。“复制为下一批”复制已填目标并自动增加 sequence；删除批次会重新连续编号。JSON 面板默认收起，与表单双向同步，可用于协议级编辑。

左侧 Tree 根据 parent_id 嵌套展示设备，能力挂在所属设备下；可展开/折叠单节点或全部节点。搜索时保留匹配项的祖先路径。结构关节折叠展示，不伪造可执行能力。
点击发送 Write 直接提交，不再弹出二次确认。每次明确点击都生成新的 request_id，同一流内所有批次共用该 ID，实际 ID 同步到高级 JSON、反馈和查询上次 Write 状态。修改参数后无需手动换 ID；相同参数再次点击也表示新执行。网络失败不自动重试 Write，结果未知时先查询上次状态。服务端的 request_id 去重语义和 Python SDK 保持不变。

RoboDojo 的 `move_joints` / `move_eef` 参数卡提供「Read 当前状态」，将当前实测的 `joints_pos` / `end_pose` 填入 `joint_positions` / `target_pose`。批次包含多个可回填目标时，「Read 全部状态」用一次多目标 ONCE Read 取得同一快照。只修改对应目标字段，保留容差、模式、request_id 和其他批次；不会发送 Write。读取期间锁定编辑，读取失败或状态超过 1 秒不改参数。映射按明确契约识别，不猜测其他厂商同名能力；夹爪命令与实测开度含义不同，不自动填入夹爪参数。

## 反馈与取消

服务下拉框新增「RoboDojo Map」。这是独立的只读目录模式：支持机型筛选、类型路径树、实际节点与机型变体切换，并展示输入/输出 Schema、语义、依赖、资源、契约及固定提交来源。目录不注册为 RAP 服务，没有 Read/Write 按钮，也不会发起发现或执行 RPC。切回已保存服务恢复原调试页面；没有已保存服务时默认打开目录。详见 [目录定义](map-catalog.md)。

浏览器通过 HTTP NDJSON 实时接收每条 WriteEvent / DataFrame，不等待调用结束后批量展示。
网页的“取消原 Write”通过 `/api/cancel` 找到后台持有的**原 gRPC call** 并调用 `cancel()`，
不会发送 另一条 `Write.control`。HTTP 只是浏览器传输桥，不增加 RAP RPC。

取消响应只代表取消请求已发出。点击“查询上次 Write 状态”使用
`Read(operation={request_id:...}, mode=CONTINUOUS)` 等到服务端终态。
原 Write 取消后不能再从原流获取终态。reset 等管理操作遵循原能力的取消语义，不承诺撤销。
正常离开网页会请求取消；连接错误会尝试取消，异常断网仍受 gRPC 超时约束。

页面与下载记录最多保留最近 100 条消息；后端另限制保留总量约 8 MiB（单帧可超过）。
超过保留上限只丢弃旧预览，**不会取消执行或订阅**。下载记录的 `truncated` 标记说明缺失；
审计大字段经过摘要处理，不是完整实验归档。RPC 超时范围 0.1–900 秒，默认页面 60 秒。
gRPC OK 和 `operation.status` 分开显示，不把失败动作当成功，不自动重试 Write。

## 验证与发布

```bash
pytest -q
node --check rap/debug/app.js
node --check rap/debug/video-preview.js
```

`rap/tests/test_debug.py` 使用真实本地 HTTP → gRPC → Mock，覆盖接口发现、多目标多批次执行、
实时取消和收尾订阅、持续读取、图像、PCM 及环境 reset；不操作仿真或真机。

浏览器通信与表单回归使用源码里的独立合成测试服务：

```bash
python -m rap.tests.support.mock --audio --bind 127.0.0.1:50059
rap-debug --address 127.0.0.1:50059 --port 12890 --data /tmp/rap-web-test
# 另一个终端；需已安装 playwright 或 PLAYWRIGHT_MODULE 指向 playwright-core
TEST_TOOL_URL=http://127.0.0.1:12890 node rap/debug/tests/debug.test.cjs
TEST_TOOL_URL=http://127.0.0.1:12890 node rap/debug/tests/forms.test.cjs
```

RoboDojo 浏览器测试默认核对 `robodojo-test`，可通过 `TEST_TOOL_RUNTIME_ID` 指定实例。

独立 `rap/debug/tests/video-preview.test.cjs` 仅执行 Read，覆盖三路 MJPEG、单路切换、连续 RGB、停止隔离、视频故障和窄屏布局，可对指定 RoboDojo v3 验收：`TEST_TOOL_URL=http://127.0.0.1:12891 node rap/debug/tests/video-preview.test.cjs`。对已配置三路 WHEP 和 RGB 的设备，将 `TEST_TOOL_URL` 指向选中它的控制台地址，运行 `node rap/debug/tests/whep-preview.test.cjs` 验证播放、切换、停止及断流回退。

部署默认只绑定 loopback；显式 LAN 绑定应复用既有可信网络边界。HTTP 变更请求保留同源检查与随机 token，
不替代身份认证。旧 Test Tool 与 v3 使用独立进程、端口、venv 和数据目录，避免旧设备地址簿被覆盖。

## 协议执行管理

Describe.execution 声明 query/control 支持；旧服务没有该字段时，页面禁用协议执行管理，避免未知字段被旧服务忽略。
只读服务 query=true、control=false。设备树不注册 operations/control，也没有虚拟 runtime 节点。
Read / Write 的对象选择器切换“设备能力”与“执行管理”；协议表单提供 request_id / operation_id 和 cancel / pause / resume。
控制是独立的一条 Write，自动结束输入，与动作批次互斥；每次点击发送生成新的控制请求 ID。
WriteEvent.operation 是控制请求自身的记录，operation.control.operation 是被控制操作的状态。
“查询上次 Write 状态”始终引用上次设备写入，不会被后续执行控制的请求 ID 覆盖。
取消原 Write 按钮仍直接取消原 RPC；无需二次确认，相机预览独立运行。

## Describe 断线处理

Describe 失败时返回 connected=false 和错误信息，description 可能为空。页面清空旧设备树和节点计数、禁用发送，并保留原始连接错误；不对空响应渲染能力。重新发现成功后恢复设备树。刷新期间 HTTP 失败也不会留下上一台设备的树。

`node rap/debug/tests/disconnect.test.cjs` 使用本地合成 HTTP 响应验证首次断线、方法切换、在线后断线、重连及 HTTP 失败，不连接 RAP 或发送设备调用。
