# 已有机型部署

## 1. 从当前源码选择适配器

如果用户给了正在运行的 RAP 地址，先用 Describe 核对 runtime ID 和能力，再用 Read 验证所需的状态或画面。确认是目标实例后，直接接入平台。缺少可用 RAP 实例时，再部署设备侧。

从当前 checkout 的 `rap-runtime/` 读取适配器目录。下面的命令只列出各一级子目录自己的 README，不加载 SDK 或启动设备。

```sh
for entry in rap/adapters/*/README.md; do
  if [ -f "$entry" ]; then printf '%s\n' "$entry"; fi
done
```

1. 读各 README 的开头和部署入口，查看它接的是仿真、真机还是离线替身，以及适用的原生后端。通用模块和只有开发说明的目录不作为可部署选项。核对当前 `rap --help` 中的 `--adapter` 和所选参数。尚未安装 RAP 时先查本 checkout 的 [CLI 解析器](../../rap/server.py)。
2. 用户已给出设备或仿真器时直接匹配对应入口。目标仍不明确时，向用户列出从当前目录发现的适用选项，只补问影响选择或部署的事实，例如真机还是仿真、目标主机或已安装的 SDK。
3. 确定后只打开该适配器的部署文档。按其机型注册表、任务目录或原生发现核对具体机型、SDK 和资产。相同机型的新地址、实例、资产位置或标定沿用已有适配器。确认当前实现不支持所需原生布局、SDK 或控制语义时，转到[新机型接入](add-machine.md)。

仓库升级或更换分支后重新从目录发现。各适配器维护自己的安装来源、版本、环境和启动参数。

## 2. 用提交的代码和实际 CLI 建立预检

在目标主机核对源码 SHA、原生依赖及其版本、实例身份、现有进程及资源。确认 RAP 地址、空闲端口、相机或 GPU 等资源的占用、私有配置和标定来源。新实例使用独立可写的输出目录，并记录如何停止本次启动的进程。

按所选适配器的部署说明安装或复用原生环境，使用与该后端匹配的 RAP 安装方式。准备好 RAP 环境后，在 `rap-runtime/` 中核对命令。使用 [RoboDojo](../../rap/adapters/robodojo/deploy/README.zh.md)以只读方式验证。

```sh
rap --help
python tools/describe_snapshot.py --help
python tools/preflight_readonly.py --help
rap-contracts check
```

## 3. 启动与验收

信息齐备且用户已授权安装时，Agent 按所选指南执行，依次检查安装、启动、读取和平台发现。若需操作方参与，从当前阻塞点说明所需信息和对应步骤。使用实际主机参数及 [新实例记录模板](onboarding-record-template.md)，把配置、凭据及验证产物放在受控位置。

首次部署按适配器说明启用 `--read-only` 并绑定已核实的 loopback 端口。仿真按说明分配独立 worker、场景及资源。跨主机访问按 [XR Harness 部署](../../../DEPLOY.md#install-rap) 配置受限网络或端口转发。使用 XR Harness 安装器时，先从适配器准备好原生依赖，再按同一文档配置 `rap.deployment`。

对本次只读实例执行以下共用检查，然后运行适配器说明中的实际数据探测。命令中的尖括号是待填写项。

```sh
python tools/describe_snapshot.py --address 127.0.0.1:<端口> \
  --expected-runtime-id <实例ID> --expected-protocol-version 3 \
  --output <新目录>/archive
rap-contracts check --description <新目录>/archive/describe.json
python tools/preflight_readonly.py --config <脱敏部署检查表>.json \
  --describe <新目录>/archive/describe.json --output <新目录>/preflight.json
```

用[预检示例](preflight-examples.md)填写本次期望。预检核对身份、只读访问、健康状态及指定声明字段。实际 Read 还要核对原生状态、单位、采样时间、帧解码和新鲜度，缓存或启动成功不能代替这些检查。按本次声明和需求分别验收写入、到位、任务评分、录像和浏览器媒体。涉及真机动作时，按授权的设备和动作执行。详细检查见[端到端验收流程](end-to-end-deployment.md#4-只读验收)；用到共享媒体桥时再读 [WHEP 配置](../recipes/shared-whep-media.md)。

需要跨机型 TCP policy 时，按[可移植 policy](../portable-policy.md)使用真实标定。从实际运行的实例生成模板，补齐实测数据后重新启动并导出声明。生成模板本身不执行标定。

## 4. 平台接入和交付

在平台的「已注册 RAP 机 → 添加」填写平台实际可达的 `host:port`。自动化可调用 `POST /system0/configure`，请求为 `{"id":"<新连接ID>","motion_addr":"<可达地址>","label":"<名称>"}`。检查 `ok`、`connected` 和发现错误，再从 `/system0/machines/<ID>` 核对 runtime ID 和实际能力。平台可以将全只读设备用作输入源，执行端资格由实例实际声明决定。仅重读现有声明时使用 `POST /system0/refresh` 并传入 `{"system0":"<连接ID>"}`。

交付实际地址、runtime ID、版本、所用适配器文档、平台发现结果及已测/未测项。发生部署失败时，保留本次报告与配置，仅回退本次启动或修改的资源。更新已有部署时，另读[版本升级与 OTA](../operations/rap-upgrades.md)。
