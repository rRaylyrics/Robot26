# RoboDojo Map

RAP Web 的服务下拉框提供 **RoboDojo Map**，用于查看固定版本的 RAP v3 设备树和能力声明。页面按节点显示 Schema、单位、坐标系、依赖、资源、契约与来源。实时可用能力以运行实例的 Describe 为准。

静态目录随包保存在 `rap/debug/data/map-catalog.json`，由 `GET /api/map` 读取。目录没有在线设备连接，打开页面不会发起 RAP 请求。

在 `rap-runtime/` 中，使用已审查的 RoboDojo Describe JSON 重建目录。公开提交前，从该描述中清理站点地址、标定及其他本地数据。

```sh
python tools/build_map_catalog.py --description /path/to/describe.json \
  --source-branch open --revision "$(git rev-parse HEAD)"
```

能力声明及命名规则见 [RAP MAP 枚举（v3）](rap-map-v3.md)。
