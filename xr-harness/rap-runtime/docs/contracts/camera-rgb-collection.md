# Camera RGB collection v1 草案

URI：`rap://draft/camera/rgb-collection/v1`。
正文 pin：`sha256:0343575b1ae347087ffb2b2101a7ab61405f80b4e633923019e073db9eb2ad7c`。

目标是让 Desktop、X2Real、EX002 的 cam.rgb 通过同一共享正文声明聚合读取，
使用实例参数表达实际成员与读取频率。实现位于 `rap/adapters/common/camera_group.py`，
注册由 native_contracts 显式参数化，不通过丢弃未知字段制造相同摘要。
RoboDojo 使用自己同快照采集的既有契约；不能仅因能力同名就替换成此草案。

## 已声明语义

- 一次 Read 将组目标和显式叶子目标去重，调用一次原生批量读取。
- 缺少成员、缺少图像、非正采样时间或时钟不一致时失败，不静默返回部分结果。
- RGB 各成员真实采样时间差不得超过 100 ms；这不是硬件同步承诺。
- images 中每个成员保留 target、编码、frame_id、采样时间、时钟和时间来源，图像为 Base64 data。
- 组 Sample 的时间取成员最早采样时间，返回实际 skew_ms，不能把它解释为三路同时曝光。
- 读取不占运动控制资源；视频地址使用另一个 rgb_stream collection 契约，不保证同步。

## 不能升为 active 的原因

当前输出 schema 仅约束 images 为 object 数组，尚未把上述成员字段和编码要求完整写入 schema；
conformance_suite 尚为空，没有可固定的公共正例/负例套件；未取得独立评审和两个独立实现的通过记录。
三个适配器复用同一 CameraGroup 代码，不能简单按三个适配器计成三个独立实现。

下一版需要明确 schema、来源时钟/过期规则和可执行的套件，并采用新版本 URI，
不能在本 v1 pin 下更改正文。测试至少覆盖成员缺失、时钟冲突、时间差超限、空图像、
重复组/叶子去重、连续订阅取消，以及真实图像解码和时间戳追溯。
物理曝光同步及相机故障恢复需要独立硬件验收，不能用假驱动测试冒充。

本提案只登记草案事实，没有虚构评审人、独立实现者或 supersedes 决议。
