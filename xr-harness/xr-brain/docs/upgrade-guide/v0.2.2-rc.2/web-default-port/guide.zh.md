---
kind: upgrade-guide
description: "默认 Web 监听端口从 3080 改为 5008。"
---

# Web 默认使用端口 5008

[English](guide.md) | 中文

## 变更

未显式指定监听端口的 Web profile 现在使用 `http://127.0.0.1:5008`，取代端口 3080。从 Web 模板创建的 XR profile 同样适用。显式的 `webserver.config.port` patch 或 `--port` 参数仍选择指定端口。

## 迁移

1. 将使用旧默认端口的浏览器书签和反向代理回源更新为 `http://127.0.0.1:5008`。单独部署 Cerebellum 时，将 `CEREBELLUM_XRH_HARNESS_URL` 更新为可达的 Harness URL。
2. 检查 `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 中的 `webserver` 行。将显式的 `port: 3080` 改为 `port: 5008`，或在其他部署需要时保留明确指定的端口。
3. 通过 `dsh --profile <profile> --no-open` 重启 profile，打开打印的 URL。需要保留旧端口时，传入 `--port 3080`。
