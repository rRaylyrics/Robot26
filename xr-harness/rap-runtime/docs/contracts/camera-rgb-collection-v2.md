# Camera RGB collection v2 草案

URI：`rap://draft/camera/rgb-collection/v2`；精确正文摘要见包内 catalogue.json。
它继承 v1 的有界时间差语义，补齐成员身份、编码、源时钟/时间、Base64 字节、真实 skew_ms 的 schema，
并声明带代码 pin 的相机读取套件。实现仍调用一次原生批量读取，不顺序发起多个 RPC。

输出为 images、synchronization=bounded_skew、skew_ms。images 至少一项，每项包含
target(instance_id/capability=rgb)、data、encoding、frame_id、timestamp_unix_ns、clock_id、timestamp_source。
PNG/JPEG 编码必须与真实字节相符；时间戳使用正整数十进制字符串；时间差不得超过 100 ms。
schema 不假装能验证 Base64 图像内容和跨项时间关系，这些由[可执行套件](../conformance.md)实际读取检查。

现有 Desktop、EX002、X2Real 共享 CameraGroup 实现，不能计为三个独立实现者。
RoboDojo 保留其同快照契约 `rap://robodojo/rgb-group/v3`，不降级到有界时间差语义。
本条目仍为 draft：没有正式独立评审、没有物理故障注入测试，也没有建立与 v1 的 active supersedes 决议。
原 v1 记录完整保留，旧客户端 pin 不会被偷偷改写。
