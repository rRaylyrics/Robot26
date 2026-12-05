# wallbrain_choice (vendored choice kit)

English | [中文](README.zh.md)

Runtime files copied byte-for-byte from the user-supplied Wall-Brain choice kit
so the Watcher reuses the kit's request builder, response validation and P12a
prompt instead of maintaining a second copy of the same protocol logic.

- Source archive: `wallbrain-choice-kit-20261103.zip`
- Archive SHA256: `1361ed0fcddd12a9aa99305034da4294be132de54b17dea1093ab3450abae187`
- Approved unpacked reference: `var/acceptance-wallbrain-watcher-20261111/upstream/wallbrain-deploy-eval/assets/choice-kit/`
- The reference kit's 9 files were confirmed byte-identical to the archive.

Vendored files and SHA256:

| file | sha256 |
|---|---|
| `client.py` | `b9dbc845709405f38771a1c58e507d29669692f3b5d66b6a36a9bb729bf0c4bc` |
| `P12a.txt` | `8967ff593f96ca74f2b323d27d8047a17ee0477c778b37beba53cd3b57632ae8` |
| `__init__.py` | `594dae90a788360f680e84f1fcab699e2bf37ea760e59cde6824363ad5710a47` |

Only these three runtime files are vendored. The kit's CLI (`__main__.py`),
`serve.sh`, examples, packaging metadata and tests are intentionally not copied;
the platform tests below exercise the same request/parse contract through the
real standard-library HTTP client.

This is **JEV-style four-way first-token scoring**, not the official
`vllm-jev` plugin and not a trained decision head. The probabilities are a
softmax over the four label tokens and are uncalibrated. The kit does not
generate a reason; the fixed explanation is part of its contract.
