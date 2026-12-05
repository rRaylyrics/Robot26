# Preflight 示例与红/绿检查

`tools/preflight_readonly.py` 要求显式非空 `expect_capabilities`；省略或空字典都 FAIL，空壳 Describe 不能通过。每项 `{}` 只断言该 `(instance_id,capability)` 存在，**不是完整 schema 验证或物理验收**；实际核对应填其真实单位、frame、顶层 contract digest 和 binding digest。工具不打开网络、不导入 adapter、不发任何原生请求。它比较保存的完整 Describe 与操作者批准的**声明事实**，返回 JSON：`PASS` exit 0、`FAIL` exit 1。`PASS` 不包含实际状态/图像读取、标定、媒体或物理验收。

## 可执行的形状与路径

```bash
# 先由真实只读 RAP 服务导出归档，再次离线核对。
python tools/describe_snapshot.py --address <实际RAP地址> \
  --expected-runtime-id <明确runtime_id> \
  --output <已创建的本次证据目录>/capture
# 结果：<证据目录>/capture/{describe.json,manifest.json}；路径和 hash 保留。

cat > <本次私有目录>/approved-expectations.json <<'JSON'
{
  "runtime_id": "x2real-deployment-1",
  "protocol_version": "3",
  "expect_all_read_only": true,
  "expect_healthy": true,
  "require_status": true,
  "expect_capabilities": {
    "left.state": {
      "reference_frame": "left_arm_neutral",
      "position_unit": "m",
      "angle_unit": "rad",
      "tool_reference": "left_arm_link6",
      "joint_count": 6
    },
    "left.gripper.state": {
      "position_unit": "rad"
    },
    "camera.front.depth": {"encoding": "png"}
  }
}
JSON
python tools/preflight_readonly.py \
  --config <本次私有目录>/approved-expectations.json \
  --describe <本次证据目录>/capture/describe.json \
  --output <本次证据目录>/preflight-result.json
```

以上仅验证本仓库 EX001 现有声明的字段形状；`left.arm6a...` 之类真实未知布局要从对应 binding 生成，不能把示例改成实际 ArtiXon 支持证明。`scalar_closed/scalar_open` 只接受从 native `GetCapabilities` 得到的非秘密实测限值；不从示例或其他末端推断。

`expect_all_read_only` 只有 `true` 允许，且要求时效内 `execution.control=false`。要查健康必须 `expect_healthy=true`（默认 true）并可加 `require_status=true`，防止声明版本字段缺失变成不确定 PASS。未知字段/身份/合法 JSON 之外 content 均拒绝。expectations 中的 `joint_count` 查 Device.semantics，其他选项查 device 和 definition 实际存在的 semantics，并报确切 field 路径。若设备确实没有某 field，则列为真实未声明，不应写成另一同名 field。

以上是可直接传给 `--config` 的完整 JSON 示例，不是实际部署的批准值。它的 `expect_capabilities` key 是把目标在同一个配置内聚合；字段替换到各臂/夹爪/相机的真正 capability 符合各自 binding。脚本有严格 allowlist。

## 本地红 / 绿

```bash
# 仅生成临时合成声明，完全不接触机器人或现有服务。
python -m pytest -q rap/tests/test_onboarding_tools.py

# 可直接执行测试中的纯声明、离线门禁；输出含 PASS 和预期 FAIL（test success）。
# 不需要再构造另一个临时 Python runner 或导入不必要的驱动。
```

测试 green：Read-only 能力、正确 runtime/协议、明确单位/设备关节数；red：写 capability 混入或 execution.control=true、health false、runtime 不符、错误单位/joint_count、缺实际 capability/semantics 字段、不完整 Describe 与已有输出路径。退出码必须是实际检查产生，不是打印通配 SUCCESS。

正向 camera 套件另执行 `pytest -q rap/tests/test_conformance.py rap/adapters/robodojo/tests/test_camera_group.py`，其含正/负调用语义；真正图像 suite 的 offline test 仍不认证远端观测 endpoint。新 checker 的回归必须混有错误声明能红的 fixtures，否则“每次都绿”就是 bug。新实例未填写单位/frame/物理布局前保留在落地门槛，不以最小 `{"runtime_id":...}` 模板算配置差异核对完成。

可选 `--expected-adapter` **只**在 Describe 的环境设备 `semantics.backend` 确实明确声明对应字符串时才使用；当前 Desktop/EX002 并不声明此字段。不能把设备所在 backend 或 URI/机型名猜成这个字段。省略该 flag 仍以 runtime identity、protobuf 协议版本和实际 contract/binding semantics 做 pin；缺失 backend 的合法 Describe 也可归档。
