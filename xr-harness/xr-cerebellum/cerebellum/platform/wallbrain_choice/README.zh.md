# wallbrain_choice（引入的选择套件）

[English](README.md) | 中文

运行时文件逐字节复制自用户提供的 Wall-Brain 选择套件。Watcher 共用其请求构建、响应校验和 P12a 提示词。

- 来源压缩包为 `wallbrain-choice-kit-20261103.zip`。
- 压缩包 SHA256 为 `1361ed0fcddd12a9aa99305034da4294be132de54b17dea1093ab3450abae187`。
- 经确认的解包目录为 `var/acceptance-wallbrain-watcher-20261111/upstream/wallbrain-deploy-eval/assets/choice-kit/`。
- 已确认参考套件的 9 个文件与压缩包逐字节一致。

引入的文件与 SHA256 如下。

| 文件 | SHA256 |
|---|---|
| `client.py` | `b9dbc845709405f38771a1c58e507d29669692f3b5d66b6a36a9bb729bf0c4bc` |
| `P12a.txt` | `8967ff593f96ca74f2b323d27d8047a17ee0477c778b37beba53cd3b57632ae8` |
| `__init__.py` | `594dae90a788360f680e84f1fcab699e2bf37ea760e59cde6824363ad5710a47` |

引入范围仅限这三个运行时文件。套件的 CLI（`__main__.py`）、`serve.sh`、示例、打包元数据和测试均未复制。平台测试通过标准库的真实 HTTP 客户端验证相同的请求与解析契约。

该套件采用 **JEV 风格的四选一首 token 打分**。四个标签 token 的 logits 经 softmax 得到未校准概率。它独立于官方 `vllm-jev` 插件和已训练的决策头。解释由契约固定，套件不生成推理理由。
