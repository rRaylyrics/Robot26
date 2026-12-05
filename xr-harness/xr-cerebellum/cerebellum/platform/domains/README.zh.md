# platform/domains —— server.py 的领域模块

[English](README.md) | 中文

server.py 是 HTTP 分派骨架 + 跨域共享状态 + 补丁面再导出；**领域逻辑**（payload
构造、台账读写、采样线程、外部桥接）都住在这里。每一刀只搬一个域，函数体逐行取自
原文件，旧位置留再导出，所以 `server.<原名>` 的调用点与测试零改动。

约定（与 `platform/routes/`、`platform/launch/` 同款）：

* 模块层**不许** `import server`——server 会 import 本包，模块级反向依赖会成环。
* 要读 server 的模块级状态/工具/常量，一律 `_srv().<名字>` **在调用时**延迟取：
  既避开环，又保住补丁语义（`mock.patch.object(server, "RUNS_ROOT", …)` 继续生效）。
* 纯叶子依赖（stdlib、`motion_pb2` 报文、无状态工具模块）直接 import。
* 模块自带 `__all__`，与 server.py 旧位的再导入清单逐项对应。

| 模块 | 域 |
| --- | --- |
| `takeover_audit.py` | 接管审计事件 / 10 Hz 轨迹采样 / 审计汇总 |
