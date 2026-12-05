# 部署配置

[English](README.md) | 中文

为每个部署设置自己的 RAP 地址和模型端点。Client 镜像启动时不会自动载入站点模板。需要预置配置时，挂载私有模板文件，并将 `CEREBELLUM_CONFIG_TEMPLATE` 设为容器内文件路径。Client 启动时创建缺失的配置文件，并保留已有数据。

## 示例文件

- `system0-connections.example.json` 使用文档专用地址和本机回环地址。将它复制到私有数据目录，按 [System0 部署说明](../../docs/reference/SYSTEM0.md) 填写自己的 RAP 地址。
- `standard_bag.json.example` 是空白上传模板。将它复制到私密位置后，通过 `CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG` 指向该文件。见[录制上传配置](../../DEPLOY.md#recording-upload)。
