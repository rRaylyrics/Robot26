# 可执行的相机读取一致性套件

dev12 提供 `rap-conformance-camera`。它只使用 Describe / Read，不发送 Write、reset、stop，
不注入设备故障，不推进仿真来获得新图像。最后一条是工具的调用边界；套件本身没有证明后端读取
绝不推进物理，因此报告显式排除了这项更强的保证。

## 契约与套件 pin

套件适用于两份不同的契约，不能因为复用验证程序就称它们语义相同：

- `rap://robodojo/rgb-group/v3`：同次原生采集、三路 PNG、共同采样时间与 capture_id。
- `rap://draft/camera/rgb-collection/v2`：实际成员、相同来源时钟、最多 100 ms 时间差，保留各路采样时间。

旧 `rgb-group/v2`、`rgb-collection/v1` 的正文没有修改。新版增加套件引用，后者还补齐输出 schema，
因此必须换版本。默认目录保留旧 v1 草案记录，追加新 v2 草案；没有虚构 active 升位或 supersedes 评审。

`rap/data/suites/camera-rgb-read-v1.json` 固定测试范围、明确排除项、全部用例及执行代码摘要。
契约的 conformance_suite 为 `rap://conformance/camera-rgb-read/v1@sha256:…`，摘要覆盖整个 manifest。
运行前检查 core.py 与 camera.py 的实际字节；代码变化却不更新 pin 会直接失败。
报告只能引用随包提供的这套程序，不能从报告加载代码或远程脚本。

## 运行

```bash
pip install 'rap-runtime[conformance]'
rap-conformance-camera --address 127.0.0.1:53178 \
  --instance-id cam --capability rgb --output camera-read-report.json
```

安装自当前源码时使用 `pip install '.[conformance]'`。需要 OpenCV 和 NumPy；缺少解码器会失败，
不会跳过图像检查并报告通过。测试客户端可在用户机器运行，不要求把 OpenCV 装进生产 RAP 进程。
每个 RPC 默认有 15 秒期限，--timeout 可以修改；持续采样严格读取三帧后取消原 Read。
输出文件必须不存在，防止覆盖已有 evidence 指向的原始文件。

六项必跑用例如下：

| 用例 | 类型 | 检查 |
|---|---|---|
| group_and_leaf | 正例 | 同一 Read 同时请求组和叶子；成员、schema、图像签名/解码、数据字节、坐标标签、时钟与真实时间戳对应一致 |
| continuous_cancel | 正例 | 三帧均满足同样约束，来源时间不倒退；取消原调用得到 CANCELLED，之后还能完成一次读取 |
| invalid_options | 负例 | 未声明选项返回 INVALID_ARGUMENT，不能返回样本或无错误结束 |
| duplicate_targets | 负例 | 重复目标返回 INVALID_ARGUMENT |
| invalid_rate | 负例 | 负读取频率返回 INVALID_ARGUMENT |
| binding_stable | 正例 | 前后能力稳定身份、契约/绑定指纹、参数和实现条件一致 |

每项记录 passed/failed 和具体证据，图像只记录哈希、尺寸与时间，不保存图像正文。
只有全部用例齐全且通过才得到 passed；空集合、漏项、重复项、skipped、重新标记正负例和更换 scope
都不能导入成通过证据。任一失败则 CLI 退出 1 并保存失败报告；契约不支持或 pin 不匹配等前置错误
直接失败，不产生通过报告。

这不是相机的完整物理认证：不证明曝光同步、外参准确、断连恢复、绝对采样新鲜度、传感器物理存活、
服务端已经回收所有订阅资源、后端读取不推进物理、运动安全，也不认证实现者独立性或评审人身份。
源数据可重复，套件不为制造变化发送动作或重置。

## 受信本地报告导入

报告导入是部署配置，不增加 RPC：

```bash
rap --adapter robodojo ... --verification-report /absolute/path/camera-read-report.json
```

可以重复传入 --verification-report。需要保持与出报告时相同的代码 revision、runtime_id、契约、
实例参数与绑定；任一不匹配会阻止启动。报告路径需在服务文件系统中可读，容器部署应只读挂载。
升级实现版本时，先移除旧 --verification-report 配置和对应挂载，运行新套件后再导入新报告；
不能把旧报告留在启动参数中期待自动迁移。
导入计算**实际文件字节**的 SHA256，检查全部用例、精确主体与条件，以及契约声明的 suite pin。
程序不会下载 artifact、自动信任网络报告或执行报告里的代码。

Describe.evidence 返回该本地文件引用及内容摘要，verification_status 每次 Describe 重算。
通过的报告在其条件和有效期内显示 current；失败报告显示 failed，过期报告显示 expired。
重复导入同一文件不重复追加，也不改变 binding_digest。
--valid-for-s 默认为 3600，且不允许超过 manifest 的一小时上限；这是证据适用窗口，
不保证设备在这一小时内不会故障。改变驱动或契约时应重新测试，而不是重写报告主体。

**信任边界**：操作者必须审核并信任自己明确配置的本地文件。摘要证明读取的是哪份文件，
格式检查证明内部计数一致，都不能证明文件作者没有编造结果；尚未提供签名机构、远程认证或独立评审。
驱动自行提供的旧式 evidence 也不会因此自动获得认证。该套件只覆盖相机读取，不能用它给运动能力放行。
