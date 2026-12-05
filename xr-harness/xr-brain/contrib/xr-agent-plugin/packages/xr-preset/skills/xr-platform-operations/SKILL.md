---
name: xr-platform-operations
description: 用平台工具注册 Action/VLA 地址、按模型 ID 启动任务，或在当前运行任务中切换模型。
---

平台注册的是 Action/VLA 连接。模型 ID 用来选本次执行的模型。Brain 对话模型和 Watcher 判定由各自配置管理。

## 注册和发车

1. 用户给新地址时，调用 `platform(op="write", params={changes:[{path:"vla.register", value:{uri:"wss://model.example/action"}}]})`。平台会复用唯一匹配的已注册连接，或探测协议后保存。已知协议时可传 `transport`，名称和 ID 可用 `label`、`id` 指定。成功时直接取 `committed[0].result.backend.id`；失败按工具返回的 `error` 修正后再发车。探测只做模型推理，不执行动作。需要密钥时优先用平台已保存且绑定到该地址的凭据。
2. 用户授权运行时，调用 `motion(op="run", params={mode:"queue",instruction:"Pick up the cup.",vla_backend:"<模型 ID>",confirm:true})`。多步用 `plan`，明确选择的设备可用 `overrides.system0`。已有确切模型 ID 时直接执行这一步。模型名称需要查找时，用 `platform(op="read",params={sections:"vla"})` 一次列出模型 ID。
3. 从发车回执 `effective.vla_backend` 和 `task_id` 核对实际模型及任务。启动状态与抓取结果分别以启动回执和执行反馈为准。发车结果不明时，先按 task_id 查 run_context，再决定是否重试。

注册授权只覆盖保存连接。把模型用在这次任务时传 `vla_backend`，不要改平台默认，也不要把新地址填进运动指令。用户说「用刚注册的那个」时使用上次注册回执的 ID。

## 运行中切换

用户明确要求给当前任务换模型时，沿用已知 task_id；需要定位任务或查看版本时用 `platform(op="read",params={sections:"runtime",task_id:"<任务 ID>"})`，版本在 `sections.runtime.overrides.revision`。写入 `platform(op="write",params={changes:[{path:"runtime.override",task_id:"<任务 ID>",expected_revision:2,value:{vla_backend:"<模型 ID>"}}]})`。已有版本时带上实际值。平台按该任务绑定的设备验证，写入成功表示将于下个控制周期应用。出现版本冲突时重读任务，任务已经结束时按用户目标决定是否发车。
