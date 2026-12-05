# 适配器入口与验证范围

状态：当前实现导航及验收边界，不是在线设备清单。CLI choices 由 `rap/server.py:build_parser()` 定义，真实实例能力来自当前 Describe；入口、源码或测试存在都不表示原生环境可用。

各后端共用 [RAP 适配器通用开发规范](adapter-compatibility.md)。

| 入口 | 原生实现边界 | 按需资料 |
|---|---|---|
| robodojo | 固定官方源码/资产、独立 Isaac owner、局部扩展和 overlay | [后端入口](../rap/adapters/robodojo/README.md)、[部署](../rap/adapters/robodojo/deploy/README.md) |

公共坐标 policy 只有在原生能力、实际标定和当前契约匹配时启用，不能替代原生 frame、控制模式或完成语义；见 [可移植 policy](portable-policy.md)。

## 验证时区分这些结论

| 层次 | 能确认什么 | 还不能确认什么 |
|---|---|---|
| 源码、schema 与假 SDK/ROS 测试 | 实现路径、协议、转换和失败/取消回归 | 原生环境、真实状态/像素或运动 |
| 实例 Describe / 原生只读 | 当前身份、绑定、声明以及按实际采样核验的数据 | 写入到位、任务成功或浏览器播放 |
| 原生 Write 与 stop/finish | 指定操作的实际应用、部分/未知结果和清理 | 其他机型/资产或物体任务结果 |
| 媒体/录制专项 | 实际源帧、浏览器解码、时钟和连续性 | 与同名能力不同绑定的实例表现 |

验收记录同时绑定源码 SHA、原生 SDK/资产、实例参数、标定和 contract/binding digest。代码/资产/标定改变后，旧记录不能作为当前通过。新实例使用 [已有实例部署](onboarding/deploy-existing.md) 核对实际来源和所有权；写入操作遵循会话已明确授权的对象与范围。
