# Repository layout

| Path | Responsibility |
| --- | --- |
| rap/adapters/ | Device and simulator adapters, adapter-specific assets, documentation, and tests |
| rap/protocol/ | Public gRPC protocol and generated Python bindings |
| rap/runtime/ | Shared device server, capability binding, and runtime mechanisms |
| rap/debug/ | Debug application and runtime inspection |
| docs/ | Protocol, capabilities, operations, and onboarding guides |
| tools/ | Development and verification commands |

## Source file index

<!-- file-index:start -->
| File | Responsibility |
| --- | --- |
| `.dockerignore` | 过滤容器构建上下文中的环境、Git、缓存和私密文件 | 公共 |
| `.gitignore` | 忽略本地环境、缓存、构建和私密运行资料 | 公共 |
| `AGENTS.md` | 常驻的开发范围、目录归属、运行契约与按任务导航；专项细节按需读取 | 公共 |
| `README.md` | 项目用途、开发/Mock 上手、后端及任务导航；完整目录与历史记录按需展开 | 公共 |
| `README.zh.md` | 对应 README 的中文入口和操作导航 | 项目用途、开发/Mock 上手、后端及任务导航；完整目录与历史记录按需展开 |
| `SKILL.md` | 接入机型/环境或新增能力的可发现技能；正文分流实例部署、原生实现与契约复用，按需链接细节 | 公共 |
| `docs/adapter-compatibility.md` | 各适配器和平台共用的自动发现、转换、执行与跨后端验收规范 | 公共 |
| `docs/assets/rap-runtime-architecture-light.png` | RAP Runtime 架构图（浅色位图） | 公共 |
| `docs/assets/rap-runtime-architecture-light.svg` | RAP Runtime 架构图（浅色源图） | 公共 |
| `docs/assets/rap-runtime-architecture.png` | RAP Runtime 架构图（深色位图） | 公共 |
| `docs/assets/rap-runtime-architecture.svg` | RAP Runtime 架构图（深色源图） | 公共 |
| `docs/camera-calibration.md` | 规范/操作文档：相机与 TCP 坐标契约；范围和当前验证状态见正文 | 公共 |
| `docs/camera-group.md` | 规范/操作文档：cam.rgb 与相机坐标；范围和当前验证状态见正文 | 公共 |
| `docs/capabilities.md` | 规范/操作文档：RAP 能力总表与目录约定；范围和当前验证状态见正文 | 公共 |
| `docs/capability-declarations.md` | 规范/操作文档：硬件节点上的能力声明：实验版本；范围和当前验证状态见正文 | 公共 |
| `docs/conformance.md` | 规范/操作文档：可执行的相机读取一致性套件；范围和当前验证状态见正文 | 公共 |
| `docs/contract-governance.md` | 规范/操作文档：契约目录、迁移报告和验证证据；范围和当前验证状态见正文 | 公共 |
| `docs/contracts/camera-rgb-collection-v2.md` | 规范/操作文档：Camera RGB collection v2 草案；范围和当前验证状态见正文 | 公共 |
| `docs/contracts/camera-rgb-collection.md` | 规范/操作文档：Camera RGB collection v1 草案；范围和当前验证状态见正文 | 公共 |
| `docs/debug.md` | 规范/操作文档：RAP v3 Test Tool；范围和当前验证状态见正文 | 公共 |
| `docs/device-forms.md` | 规范/操作文档：设备形态与命名（强制规范）；范围和当前验证状态见正文 | 公共 |
| `docs/documentation.md` | 目录所有权、增删移动联动维护、三入口分工、渐进式披露、案例/历史及验证责任规范 | 公共 |
| `docs/map-catalog.md` | 规范/操作文档：完整 Map：已收录机型声明的只读并集；范围和当前验证状态见正文 | 公共 |
| `docs/nodes.md` | 规范/操作文档：设备节点 URL（RAP v3）；范围和当前验证状态见正文 | 公共 |
| `docs/onboarding/README.md` | 按任务选择已有实例、新机型、能力补齐和契约流程；不把历史实验当当前待办或门禁 | 公共 |
| `docs/onboarding/README.zh.md` | 对应 README 的中文入口和操作导航 | 按任务选择已有实例、新机型、能力补齐和契约流程；不把历史实验当当前待办或门禁 |
| `docs/onboarding/add-machine.md` | 先发现已有适配器，再为新原生布局、SDK 或环境实现声明、验证和适配器部署入口 | 公共 |
| `docs/onboarding/capability-completion.md` | 规范/操作文档：RAP MAP 能力补齐规范；范围和当前验证状态见正文 | 公共 |
| `docs/onboarding/capability-governance.md` | 规范/操作文档：MAP 能力缺口、复用与平台注册；范围和当前验证状态见正文 | 公共 |
| `docs/onboarding/contract-proposal-template.md` | 规范/操作文档：RAP V3 契约提案（模板）；范围和当前验证状态见正文 | 公共 |
| `docs/onboarding/deploy-existing.md` | 从当前目录发现适配器，按所选说明部署，并完成共用只读预检、平台注册和回退 | 公共 |
| `docs/onboarding/end-to-end-deployment.md` | 规范/操作文档：端到端部署全新设备流程；范围和当前验证状态见正文 | 公共 |
| `docs/onboarding/onboarding-record-template.md` | 规范/操作文档：RAP v3 新实例部署记录（模板）；范围和当前验证状态见正文 | 公共 |
| `docs/onboarding/preflight-examples.md` | 规范/操作文档：Preflight 示例与红/绿检查；范围和当前验证状态见正文 | 公共 |
| `docs/operations/rap-upgrades.md` | RAP 版本升级和未来 OTA 的发布、兼容、排空、切换与回退约束 | 公共 |
| `docs/operations/read-capacity.md` | 公共快照共享、部署机器容量、内存/发送预算、执行查询保留量及合成压测规范 | 公共 |
| `docs/operations/whep-bridge.md` | 规范/操作文档：Public WHEP recipe: external MediaMTX + CPU ffmpeg；范围和当前验证状态见正文 | 公共 |
| `docs/platform-adapters.md` | 按当前 CLI/实现定位后端，区分源码、只读、实际执行和媒体验收，不维护在线 ready 清单 | 公共 |
| `docs/portable-policy.md` | 规范/操作文档：同一份 policy 切换执行后端；范围和当前验证状态见正文 | 公共 |
| `docs/protocol.md` | 规范/操作文档：RAP v3：设备能力上的 Describe / Write / Read；范围和当前验证状态见正文 | 公共 |
| `docs/public-model.md` | 规范/操作文档：硬件节点与公共能力模型；范围和当前验证状态见正文 | 公共 |
| `docs/rap-map-v3.md` | 规范/操作文档：RAP MAP 枚举（v3，2026-11-13）；范围和当前验证状态见正文 | 公共 |
| `docs/recipes/shared-whep-media.md` | 规范/操作文档：Shared WHEP media configuration recipe；范围和当前验证状态见正文 | 公共 |
| `docs/reference/dynamic-channels.md` | 规范/操作文档：Dynamic Channel Describe hook；范围和当前验证状态见正文 | 公共 |
| `docs/reference/execution-evidence.md` | 执行结果、原生/Unix/模拟时钟与部分/未知状态溯源；修改 RTC、仿真或观测时按需核对 | 公共 |
| `docs/reference/whep-bridge-api.md` | 规范/操作文档：`rap.media.whep` API (integration-fixed)；范围和当前验证状态见正文 | 公共 |
| `docs/repository-layout.md` | 完整当前源码目录、每个目录/文件的职责与所有权；文件增删移动时必须同步维护 | 公共 |
| `pyproject.toml` | 包元数据、可选依赖、CLI、package-data 和 pytest 发现规则 | 公共 |
| `rap/__init__.py` | RAP 运行包入口及公开版本标识 | 公共 |
| `rap/adapters/__init__.py` | 后端适配器命名空间；不创建原生驱动 | __init__.py |
| `rap/adapters/common/__init__.py` | Python 包入口 rap/adapters/common；Adapter-neutral device/arm/camera helpers; native backends own their handlers. | common |
| `rap/adapters/common/arm_frames.py` | 由明确 PolicySpec/标定和动态观测生成空间图；不按机型名字猜坐标 | common |
| `rap/adapters/common/arm_group.py` | 跨后端标定双臂 policy 的纯组合、空间转换、状态及完成判定；原生差异委托后端 PolicySpec | common |
| `rap/adapters/common/camera_group.py` | 多个真实相机的图像聚合、时间偏差与数据完整性校验 | common |
| `rap/adapters/common/declarations.py` | 跨后端可复用的状态、图像、媒体及几何能力声明构造 | common |
| `rap/adapters/common/device_forms.py` | 实体命名、arm/cam 分组及 side/class 属性的标准设备树构造 | common |
| `rap/adapters/common/episode_budget.py` | 当前回合预算的公共 RAP 契约、选择校验和原生 owner 调用 | common |
| `rap/adapters/common/opening.py` | 后端标定驱动的版本化开度接口；读写、轨迹与 RTC anchor 一致归一化，保留原生采样与反馈证据 | common |
| `rap/adapters/common/policy.py` | 类型化 PolicySpec 及显式后端加载；SDK 编码/坐标/schema 属于后端 policy 模块 | common |
| `rap/adapters/common/pose.py` | 与 SDK 无关的米/XYZW 位姿、矩阵、组合与误差计算 | common |
| `rap/adapters/common/recording_read.py` | 多后端共享的原生曝光组只读流；游标跳过未推进的物理步，空闲不重复传图，取消等待原生读取收尾 | common |
| `rap/adapters/common/tools/__init__.py` | 后端维护命令命名空间，导入本身不打开设备、SDK、网络或 worker | common |
| `rap/adapters/common/tools/native_readonly.py` | 接受显式工厂的共享只读三 RPC 验收、数据解码与报告；不选择或导入特定原生 SDK | common |
| `rap/adapters/robodojo/README.md` | robodojo 后端原生代码、专用工具/资料、部署依赖及验证边界导航 | robodojo |
| `rap/adapters/robodojo/README.zh.md` | 对应 README 的中文入口和操作导航 | robodojo 后端原生代码、专用工具/资料、部署依赖及验证边界导航 |
| `rap/adapters/robodojo/__init__.py` | Python 包入口 rap/adapters/robodojo；RoboDojo integration. Importing RAP never imports Isaac Sim. | robodojo |
| `rap/adapters/robodojo/adapter.py` | robodojo：适配器入口：设备/能力装配、validate/execute/read 与生命周期 | robodojo |
| `rap/adapters/robodojo/camera_geometry.py` | robodojo：由原生观测或标定构建相机内外参与坐标 | robodojo |
| `rap/adapters/robodojo/completion.py` | robodojo：原生动作到位/完成条件判定 | robodojo |
| `rap/adapters/robodojo/constants.py` | robodojo：后端共享常量、设备及相机映射 | robodojo |
| `rap/adapters/robodojo/deploy/Dockerfile` | RoboDojo 原生 Isaac 5.1 基底上的 RAP 独立 venv 镜像与只读健康探针 | robodojo |
| `rap/adapters/robodojo/deploy/README.md` | 规范/操作文档：单 worker 容器；范围和当前验证状态见正文 | robodojo |
| `rap/adapters/robodojo/deploy/README.zh.md` | 对应 README 的中文入口和操作导航 | 规范/操作文档：单 worker 容器；范围和当前验证状态见正文 |
| `rap/adapters/robodojo/deploy/compose.nodes.yaml` | RoboDojo 单 worker Compose compose.nodes：端口、只读原生挂载、独立输出/缓存或媒体覆盖配置 | robodojo |
| `rap/adapters/robodojo/deploy/compose.preview.yaml` | RoboDojo 单 worker Compose compose.preview：端口、只读原生挂载、独立输出/缓存或媒体覆盖配置 | robodojo |
| `rap/adapters/robodojo/deploy/compose.whep.yaml` | RoboDojo 单 worker Compose compose.whep：端口、只读原生挂载、独立输出/缓存或媒体覆盖配置 | robodojo |
| `rap/adapters/robodojo/deploy/compose.yaml` | RoboDojo 单 worker Compose compose：端口、只读原生挂载、独立输出/缓存或媒体覆盖配置 | robodojo |
| `rap/adapters/robodojo/deploy/isaac61/LICENSE.IsaacLab` | 随 RoboDojo Isaac 6.1 兼容补丁保留的 IsaacLab 原始许可 | robodojo |
| `rap/adapters/robodojo/deploy/isaac61/isaaclab.patch` | RoboDojo IsaacLab 6.1 独立副本适配补丁；不修改共享官方环境 | robodojo |
| `rap/adapters/robodojo/docs/capability-declarations.example.json` | 结构化 robodojo-capability-declarations；字段 source, package_version, protocol_version, devices, status；来源/就绪状态以正文为准 | robodojo |
| `rap/adapters/robodojo/docs/isaac61.md` | 规范/操作文档：Isaac Sim 6.1；范围和当前验证状态见正文 | robodojo |
| `rap/adapters/robodojo/engine.py` | robodojo：原生引擎装配、运行边界与状态/动作协调 | robodojo |
| `rap/adapters/robodojo/extensions/NOTICE` | robodojo 扩展/兼容层来源和许可边界说明 | robodojo |
| `rap/adapters/robodojo/extensions/__init__.py` | RoboDojo 本地原生扩展：__init__；不修改固定官方源码 | robodojo |
| `rap/adapters/robodojo/extensions/action_executor.py` | RoboDojo 本地原生扩展：action_executor；不修改固定官方源码 | robodojo |
| `rap/adapters/robodojo/extensions/planner.py` | RoboDojo 本地原生扩展：planner；不修改固定官方源码 | robodojo |
| `rap/adapters/robodojo/extensions/scene.py` | RoboDojo 本地原生扩展：scene；不修改固定官方源码 | robodojo |
| `rap/adapters/robodojo/extensions/trajectory.py` | RoboDojo 本地原生扩展：trajectory；不修改固定官方源码 | robodojo |
| `rap/adapters/robodojo/frames.py` | robodojo：后端原生坐标与变换声明 | robodojo |
| `rap/adapters/robodojo/grasp_geometry.py` | robodojo：从原生碰撞几何/关节参考计算抓取中心 | robodojo |
| `rap/adapters/robodojo/gripper.py` | robodojo：原生夹爪驱动、随动关系及测量/命令语义 | robodojo |
| `rap/adapters/robodojo/isaac61/NOTICE` | robodojo 扩展/兼容层来源和许可边界说明 | robodojo |
| `rap/adapters/robodojo/isaac61/__init__.py` | Python 包入口 rap/adapters/robodojo/isaac61；Isaac 6.1 imports owned by RAP; the official checkout remains read-only. | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/environment/__init__.py` | RoboDojo Isaac 6.1 定向 overlay：env/environment/__init__.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/environment/base_env.py` | RoboDojo Isaac 6.1 定向 overlay：env/environment/base_env.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/environment/task_env.py` | RoboDojo Isaac 6.1 定向 overlay：env/environment/task_env.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/isaac61_compat.py` | RoboDojo Isaac 6.1 定向 overlay：env/isaac61_compat.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/planner_manager/curobo_planner.py` | RoboDojo Isaac 6.1 定向 overlay：env/planner_manager/curobo_planner.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/reward_manager/func_parser.py` | RoboDojo Isaac 6.1 定向 overlay：env/reward_manager/func_parser.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/objects/fluid.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/objects/fluid.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/objects/garment.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/objects/garment.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/objects/ground.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/objects/ground.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/objects/rigid.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/objects/rigid.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/objects/surface_cloth61.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/objects/surface_cloth61.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/objects/table.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/objects/table.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/overlay/env/scene_manager/scene_manager.py` | RoboDojo Isaac 6.1 定向 overlay：env/scene_manager/scene_manager.py；仅替换清单声明模块，不改上游 | robodojo |
| `rap/adapters/robodojo/isaac61/sources.json` | RoboDojo 原生及 overlay 固定 revision 与逐文件哈希对照 | robodojo |
| `rap/adapters/robodojo/media.py` | robodojo：后端原生媒体采集、缓存与发布装配 | robodojo |
| `rap/adapters/robodojo/native_ik.py` | RoboDojo 渐进式轨迹执行的原生 IK 接口 | 公共 |
| `rap/adapters/robodojo/policy.py` | RoboDojo environment_world、plan/track 模式及原生完成语义 的 policy 编码、配置 schema 与模板 | robodojo |
| `rap/adapters/robodojo/preview.py` | robodojo：该后端缓存图像的 MJPEG 预览服务 | robodojo |
| `rap/adapters/robodojo/profiles.py` | robodojo：该后端的设备树、schema、单位、契约和原生能力声明 | robodojo |
| `rap/adapters/robodojo/public.py` | robodojo：后端声明到公共模型的空间/来源装配 | robodojo |
| `rap/adapters/robodojo/recording.py` | robodojo：原生帧、状态及动作录像的编码/保存与生命周期 | robodojo |
| `rap/adapters/robodojo/replay.py` | robodojo：原生录像状态及动作前缀的读取/回放辅助 | robodojo |
| `rap/adapters/robodojo/tests/__init__.py` | 后端测试命名空间及自有 FIXTURE_ROOT 样本锚点；排除生产 wheel | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_action_recording.py` | 回归测试：；覆盖 stream_one_clip_replay_no_new_clip_and_manual_recording_survives、failure_preserves_motion_outcome_and_recording、cancel_or_disconnect_finalizes_partial_video、cancel_before_first_batch_does_not_return_previous_video、consecutive_execute_calls_link_to_previous_final_frame 等 6 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_binding_admission.py` | 回归测试：RoboDojo binding pins, resource conflicts and pre-effect admission.；覆盖 describe_hardware_attributes_and_pinned_execute_replay_over_grpc、stale_contract_rejected_before_worker_side_effects、robodojo_arm_and_own_gripper_conflict_but_dual_arm_batch_works | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_camera_geometry.py` | 回归测试：；覆盖 optical_pose_and_environment_origin、unknown_projection_rejected、render_projection_overrides_inconsistent_usd_aperture、missing_render_projection_does_not_use_wrong_sdk_intrinsics、metadata_has_common_capture_and_live_poses 等 9 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_camera_group.py` | 回归测试：Aggregate RGB uses one capture and leaves installation geometry independent of the tree.；覆盖 group_contract_one_capture_and_unchanged_mounts、incomplete_group_fails_without_partial_delivery、group_continuous_read_cancellation_and_camera_health | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_frame_reset.py` | 回归测试：；覆盖 frame_restore_follows_only_selected_prefix_across_branches、frame_restore_rejects_invalid_index、frame_restore_rejects_missing_ancestry_and_old_analysis_traces | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_grasp_geometry.py` | 回归测试：；覆盖 contact_center_uses_innermost_face_and_area_not_vertex_average、missing_contact_face_does_not_invent_tool_offset、asset_geometry_transform_is_from_joints_not_authored_link_world_pose、asset_fingertip_extent_and_opening_bounds_preserve_tcp、total_jaw_gap_uses_both_joints_and_projected_asset_offset | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_isaac61.py` | 回归测试：6.1 import isolation: unchanged task and robot code must remain upstream.；覆盖 planner_resolves_archive_paths_without_editing_assets、simulator_and_cpu_media_use_separate_interpreters、private_base_loading_does_not_replace_native_module、overlay_routes_only_declared_modules_and_keeps_official_files_unchanged | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_media.py` | 回归测试：Shared capture, isolated encoding and video lifecycle without Isaac.；覆盖 rgbd_same_capture_lossless_and_no_physics_reads、manual_and_action_video_share_raw_frames_and_idle_is_not_recorded、capture_error_and_overrun_report_incomplete_video、empty_clip_and_no_encoding_on_producer、processes_use_shared_frames_and_slow_recorder_does_not_block_state_or_publisher 等 8 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_public_model.py` | 回归测试：RoboDojo contract identity, public graph and native stream descriptors.；覆盖 dual_arm_contract_identity_survives_different_joint_counts、describe_public_graph_and_contract_pin_before_native_effect、camera_stream_group_reads_descriptors_without_snapshot | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_recording.py` | 回归测试：Video files and engine capture semantics, without Isaac or moving a robot.；覆盖 action_keyframes_are_decoded_from_saved_video_and_bounded、keyframe_failure_preserves_saved_video、encoding_failure_is_not_reported_as_saved | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_rgb_stream.py` | 回归测试：；覆盖 http_fanout_uses_latest_capture_and_preserves_color、http_missing_camera_and_unavailable_capture、stale_capture_is_not_repeated_as_live_video、reconnect_after_idle_waits_for_fresh_encoding、describe_and_read_streams_without_encoding_images 等 7 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo.py` | 回归测试：；覆盖 rap_observe_move_feedback_score_reset_loop、explicit_target_reached_preserves_measured_failure_feedback、bad_batch_and_quaternion_never_reach_worker、cancellation_waits_for_current_step_and_drops_remaining_rows、pose_and_gripper_conventions_roundtrip 等 13 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_action_executor.py` | 回归测试：Native action preparation and interpolation without Isaac or policy services.；覆盖 prepare_eef_is_side_effect_free_and_exposes_raw_solver_result、failed_ik_can_be_rejected_without_any_execution、native_queue_preserves_eighty_percent_ramp_and_twenty_percent_hold、native_planned_sequence_preserves_curve_and_velocity_without_interpolation、native_plan_uses_current_joints_and_world_pose_without_execution 等 6 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_boundary.py` | 回归测试：；覆盖 loaded_asset_tree_and_dynamic_joint_contract、owner_captures_rgbd_and_state_once_without_advancing_physics、gripper_completion_ignores_unrequested_eef_pose、recording_start_failure_does_not_retry_or_fail_completed_motion、cancel_before_execution_does_not_inherit_previous_recording_error 等 15 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_completion.py` | 回归测试：；覆盖 completion_preserves_home_rules_after_native_stage_is_consumed、nested_conditions_preserve_native_alternating_operators、no_home_predicate_is_invented_for_other_tasks、dynamic_bowl_label_is_described_without_resolving_live_state、forbidden_lift_and_counted_presses_are_rules_not_live_counters | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_engine.py` | 回归测试：Execution/accounting tests at the native API boundary (no Isaac physics).；覆盖 reset_restores_live_rigid_gravity_from_asset、bimanual_ik_failure_moves_neither_arm_and_preserves_budget、budget_final_checks_and_read_only_score、env_snapshot_has_one_episode_and_step_without_triggering_score_or_physics、success_is_separate_from_motion_reaching_and_stops_episode 等 28 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_extensions.py` | 回归测试：RAP extension composition and reset regressions, without Isaac imports.；覆盖 reuse_only_when_scene_structure_matches、attach_reuses_handles_without_changing_official_classes、layout_reference_restored_even_when_official_loader_fails、reset_initializes_articulation_once_and_zeros_velocity_after_pose、retained_objects_receive_new_seed_pose_before_apply 等 7 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_gripper.py` | 回归测试：Regression for the X5 empty-close false grasp/false non-arrival.；覆盖 empty_closed_normalizes_to_0185_but_has_zero_physical_error、open_or_asymmetric_fingers_do_not_report_closed_or_reached、open_midpoint_and_reversed_mimic_ranges、engine_uses_effective_target_without_rewriting_native_commands、nonfinite_physical_feedback_is_not_closed 等 9 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_native_ik.py` | RoboDojo 原生 IK 与轨迹绑定回归测试 | 公共 |
| `rap/adapters/robodojo/tests/test_robodojo_official_source.py` | 回归测试：Optional offline parity against an unmodified, pinned official checkout.  Run with ROBODOJO_OFFICIAL_SOURCE=/path/to/RoboDojo; no Isaac/GPU or writes.；覆盖 native_control_feedback_limits_the_requested_gripper_target、stack_blocks_completion_and_full_score_gate_match_official、execution_primitives_match_official_ast、real_official_loader_keeps_saved_object_identity、scene_reset_uses_official_reload_lifecycle 等 6 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_rgb.py` | 回归测试：State RGB must preserve camera pixels, unlike lossy replay video/keyframes.；覆盖 native_pixels_survive_snapshot_and_state_read | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_timing.py` | 回归测试：Automatic action duration at the native boundary; no Isaac or live worker.；覆盖 blocked_gripper_finishes_without_claiming_contact_or_reached、stalled_arm_ends_at_bounded_duration_with_measured_failure、early_completion_does_not_cut_native_trajectory_short、joint_command_uses_one_native_interval_without_rap_speed_limits、two_joint_targets_share_one_native_interval_including_grippers 等 7 个入口 | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_robodojo_track_rate.py` | RoboDojo 跟踪控制周期与采样回归测试 | 公共 |
| `rap/adapters/robodojo/tests/test_robodojo_trajectory.py` | 回归测试：；覆盖 named_columns_override_equal_dimensions、locked_joints_removed_and_batch_axes_preserved、bad_names_cannot_silently_fall_back_to_dimension、unknown_dimensions_rejected | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_tools.py` | 回归测试：RoboDojo public-client examples and native snapshot probe.；覆盖 dual_arm_example_cancels_original_write_without_control_request、probe_keeps_management_out_of_native_snapshot | robodojo 测试 |
| `rap/adapters/robodojo/tests/test_whep.py` | 回归测试：WHEP's slow media consumer cannot backpressure the simulation producer.；覆盖 stalled_encoder_pipe_has_bounded_wait、descriptors_and_pair_validation | robodojo 测试 |
| `rap/adapters/robodojo/tools/__init__.py` | 后端维护命令命名空间，导入本身不打开设备、SDK、网络或 worker | robodojo |
| `rap/adapters/robodojo/tools/dual_arm_demo.py` | RoboDojo 双臂实测关节目标的流式批次及原 Write 取消演示 | robodojo |
| `rap/adapters/robodojo/tools/probe.py` | RoboDojo 环境/状态/相机探针；exercise 会 reset、运动与录像 | robodojo |
| `rap/adapters/robodojo/tools/verify_camera_group.py` | RoboDojo 三相机同帧、坐标关系与连续 Read 取消核验 | robodojo |
| `rap/adapters/robodojo/tools/verify_public_model.py` | 固定 RoboDojo 工程实例的公共模型及可选动作取消/录像验证 | robodojo |
| `rap/adapters/robodojo/track_rate.py` | RoboDojo 仿真轨迹与控制周期的协商 | 公共 |
| `rap/adapters/robodojo/transport.py` | robodojo：该后端父子进程/原生通道与请求生命周期 | robodojo |
| `rap/adapters/robodojo/whep.py` | robodojo：该后端 WHEP 进程和视频发布生命周期 | robodojo |
| `rap/adapters/robodojo/worker.py` | robodojo：原生 owner 进程/线程命令循环与 SDK 调用 | robodojo |
| `rap/capability.py` | 原生能力声明公共辅助及默认可用性构造 | 公共 |
| `rap/catalogue.py` | 公共契约目录版本、状态、迁移关系及 suite 引用校验 | 公共 |
| `rap/client.py` | 公开 Python 客户端；直接提供三 RPC 与原始流调用对象 | 公共 |
| `rap/conformance/__init__.py` | Python 包入口 rap/conformance；Pinned, bounded conformance checks. No suite is a physical safety certificate. | 公共 |
| `rap/conformance/camera.py` | 可执行相机读取 suite 与 CLI 报告生成 | 公共 |
| `rap/conformance/core.py` | suite 身份、样本、证据摘要及运行辅助 | 公共 |
| `rap/contract_tool.py` | 文件内容职责："""Offline catalogue checks and migration reports; never invokes a device. | 公共 |
| `rap/contracts.py` | 契约声明、内容 digest、正文目录和实例参数展开校验 | 公共 |
| `rap/data/contracts/catalogue.json` | 随包发布的公共契约草案目录；不证明在线机型支持 | 公共 |
| `rap/data/suites/camera-rgb-read-v1.json` | 相机读取一致性 suite 的固定语义及身份元数据 | 公共 |
| `rap/debug/__init__.py` | Python 包入口 rap/debug；Browser test tool for RAP v3 Describe, Write and Read. | 公共 |
| `rap/debug/app.js` | Test Tool 页面状态、发现、读写操作与交互装配 | 公共 |
| `rap/debug/catalog.py` | 离线 MAP 目录解析与只读视图 | 公共 |
| `rap/debug/data/map-catalog.json` | 带来源 pin 的历史及工程声明快照；不作为在线能力发现 | 公共 |
| `rap/debug/index.html` | Test Tool 页面结构 | 公共 |
| `rap/debug/map-view.js` | 历史/工程机型能力目录的只读树形展示 | 公共 |
| `rap/debug/schema-form.js` | 按公开 schema 生成参数表单与数值输入 | 公共 |
| `rap/debug/server.py` | RAP Test Tool HTTP 服务、连接配置及协议调用代理 | 公共 |
| `rap/debug/style.css` | Test Tool 页面视觉样式 | 公共 |
| `rap/debug/tests/camera-group.test.cjs` | Test Tool 浏览器/JS 回归：camera-group；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/debug.test.cjs` | Test Tool 浏览器/JS 回归：debug；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/decimal-format.test.cjs` | Test Tool 浏览器/JS 回归：decimal-format；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/disconnect.test.cjs` | Test Tool 浏览器/JS 回归：disconnect；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/execution-readonly.test.cjs` | Test Tool 浏览器/JS 回归：execution-readonly；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/forms.test.cjs` | Test Tool 浏览器/JS 回归：forms；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/joint-display.test.cjs` | Test Tool 浏览器/JS 回归：joint-display；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/map.test.cjs` | Test Tool 浏览器/JS 回归：map；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/state-prefill.test.cjs` | Test Tool 浏览器/JS 回归：state-prefill；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/video-preview.test.cjs` | Test Tool 浏览器/JS 回归：video-preview；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/tests/whep-preview.test.cjs` | RAP Web 的 WHEP 播放及回退浏览器测试 | 公共 |
| `rap/debug/tests/write-submit.test.cjs` | Test Tool 浏览器/JS 回归：write-submit；执行边界见脚本开头，部分需要显式浏览器及服务 | 调试器测试 |
| `rap/debug/video-preview.js` | 调试网页的 WHEP/MJPEG 视频预览会话及重连 | 公共 |
| `rap/declarations.py` | 能力注册及设备、依赖和资源声明一致性检查 | 公共 |
| `rap/execution.py` | 按 operation/request ID 查询执行与取消、暂停、恢复控制 | 公共 |
| `rap/io.py` | 能力 Binding 路由、schema/绑定校验、资源占用以及三 RPC 读写流 | 公共 |
| `rap/management.py` | 通过普通能力注册机器人停止、规划和环境管理；不增加 RPC | 公共 |
| `rap/media/__init__.py` | Python 包入口 rap/media；Shared RAP media libraries (import-safe, adapter-neutral). | 公共 |
| `rap/media/config.py` | 跨后端媒体环境配置和严格参数解析 | 公共 |
| `rap/media/media.example.json` | 共享媒体桥配置示例，默认 disabled；复制为私密实例配置后通过 RAP_MEDIA_CONFIG 显式加载，不自动启用媒体 | 公共媒体 |
| `rap/media/mediamtx.example.yml` | 外部 MediaMTX 的 RTSP/API/WHEP/ICE 示例，复制到服务目录后填写真实 runtime/camera 和可达地址；不由 RAP 自动启动 | 公共媒体 |
| `rap/media/whep.py` | 共享缓存 RGB 到 FFmpeg/MediaMTX 的 WHEP 发布桥与生命周期 | 公共 |
| `rap/model.py` | 后端接口、动作上下文、错误及有界原生 ACK 证据账本 | 公共 |
| `rap/nodes.py` | 可选设备节点 HTTP 展示；不替代三 RPC 或媒体 | 公共 |
| `rap/operation_journal.py` | 可选的本地 SQLite 原生动作凭证、检查点和跨重启查询 | 公共 |
| `rap/protocol/__init__.py` | Python 包入口 rap/protocol；Generated protobuf bindings; edit rap.proto and run tools/generate_proto.py. | 公共 |
| `rap/protocol/rap.proto` | 唯一公开 RAP v3 wire schema，仅 Describe/Write/Read | 公共 |
| `rap/protocol/rap_pb2.py` | 由 rap.proto 生成的 protobuf 消息；不手改 | 公共 |
| `rap/protocol/rap_pb2_grpc.py` | 由 rap.proto 生成的 gRPC stub/servicer；不手改 | 公共 |
| `rap/public_model.py` | Describe 公共身份、来源、契约及 Binding 模型装配 | 公共 |
| `rap/read_capacity.py` | 有效 CPU/内存初始容量、显式部署配置与共享字节预算；不依赖机型或 SDK | 公共 |
| `rap/read_fanout.py` | 同组目标/选项/绑定的有界快照采样与多订阅分发、慢读者隔离、generation 和收尾 | 公共 |
| `rap/runtime.py` | 设备执行状态机：动作接收、流式排队、RTC、取消、停止及资源收尾 | 公共 |
| `rap/server.py` | CLI 参数、适配器装配、gRPC 监听及进程启动关闭 | 公共 |
| `rap/service.py` | Describe/Write/Read gRPC 服务与能力路由的薄连接层 | 公共 |
| `rap/spatial.py` | 有向坐标变换图、frame 解析和动态观测取样 | 公共 |
| `rap/tests/__init__.py` | 公共测试命名空间及唯一仓库 ROOT 锚点；不运行驱动，排除生产 wheel | 公共测试 |
| `rap/tests/integration/__init__.py` | 显式测试/辅助包入口，排除生产 wheel | 跨后端测试 |
| `rap/tests/integration/test_arm_policy.py` | 回归测试：Public RPC and actual adapter translation; physical transports remain fake.；覆盖 pose_roundtrip_noncommuting_rotations_and_tool_offset、camera_command_frame_and_binding_pin、moving_tcp_frame_frozen_at_execution_and_used_for_completion、unknown_or_stale_command_frame_rejected_before_native_write、grouping_and_contract_identity_across_platforms 等 14 个入口 | 跨后端测试 |
| `rap/tests/integration/test_device_forms.py` | 回归测试：Canonical entity names and role-free declarations across backends.；覆盖 official_x2real_declares_one_arm_group_and_side_semantics、roboverse_native_arm_binding_uses_the_canonical_group_without_inventing_side、declared_adapters_name_entities_by_kind_and_declare_no_role、group_devices_is_idempotent_and_guards_the_reserved_id、describe_publishes_kind_ordinals_not_sides | 跨后端测试 |
| `rap/tests/integration/test_opening_interface.py` | 归一化开度契约及真实适配器换算回归，传输替身不代表硬件验收 | 跨后端测试 |
| `rap/tests/integration/test_server_dispatch.py` | 回归测试：Developer-only dispatch regression for server.serve; no device backend is touched.；覆盖 every_parser_adapter_dispatches_exactly_once、official_stream_guard_precedes_any_constructor、x2real_official_flag_controls_policy_wrapping、official_dispatch_forwards_explicit_runtime_id_as_media_identity、official_dispatch_forwards_env_runtime_id_as_media_identity 等 10 个入口 | 跨后端测试 |
| `rap/tests/support/__init__.py` | 显式测试/辅助包入口，排除生产 wheel | 公共测试 |
| `rap/tests/support/client_helpers.py` | 测试专用三 RPC 请求/收集/状态辅助；不是生产 SDK | 公共测试 |
| `rap/tests/support/mock/__init__.py` | Python 包入口 rap/tests/support/mock；Two simulated scalar axes and a synthetic image; no hardware dependencies. | 公共测试 |
| `rap/tests/support/mock/__main__.py` | 启动测试专用合成 RAP 服务供本机回归使用 | 公共测试 |
| `rap/tests/support/mock/audio.py` | Mock 合成麦克风及模拟扬声器 provider；仅离线协议测试 | 公共测试 |
| `rap/tests/support/mock/tests/__init__.py` | 后端测试命名空间及自有 FIXTURE_ROOT 样本锚点；排除生产 wheel | 公共测试 |
| `rap/tests/support/mock/tests/test_audio_demo.py` | 回归测试：The simulated audio example uses the public streaming client.；覆盖 audio_example_uses_public_stream_client | 公共测试 |
| `rap/tests/support/mock/tests/test_mock.py` | 回归测试：；覆盖 mock_discovery_and_reads、single_target_and_synchronized_batch、resume_completes_a_paused_action | 公共测试 |
| `rap/tests/support/mock/tools/__init__.py` | 后端维护命令命名空间，导入本身不打开设备、SDK、网络或 worker | 公共测试 |
| `rap/tests/support/mock/tools/audio_demo.py` | 仅对明确模拟的麦克风/扬声器执行音频流演示 | 公共测试 |
| `rap/tests/support/servers.py` | 测试辅助：Shared offline server fixtures; no hardware or implicit native launch.；入口 serving | 公共测试 |
| `rap/tests/support/streams.py` | 测试辅助：Public Write batch construction and terminal cancellation assertions.；入口 batch, cancelled_record | 公共测试 |
| `rap/tests/test_binding_graph.py` | 回归测试：Resolved dependency/resource identities must participate in admission pins.；覆盖 graph_change_invalidates_parent_pin_and_evidence_without_changing_contract、resolution_is_transitive_and_registration_order_independent、explicit_dependency_requirement_rejected_before_backend_use、adapter_supplied_resolution_cannot_hide_real_resource_or_dependency、resource_identity_change_rejects_old_write_pin_over_grpc_before_accepted | 公共测试 |
| `rap/tests/test_camera_group.py` | 回归测试：Group timestamps and missing sensors must not be disguised as synchronization.；覆盖 group_rejects_unaligned_or_missing_frames、leaf_and_group_read_share_one_native_call | 公共测试 |
| `rap/tests/test_cancel_partial_result.py` | 回归测试：A cancelled execution keeps the provider's measured partial result.  Exercised through the real Runtime write path: the adapter's ``execute`` raises ``ActionCancelled(result=...)`` and the terminal Operation must carry that dict, without changing how a plain ``ActionCancelled()`` ends.；覆盖 cancelled_partial_result_is_published、finish_metadata_does_not_erase_partial_result、legacy_cancel_without_result_still_cancels | 公共测试 |
| `rap/tests/test_catalogue.py` | 回归测试：Governance fixtures describe fictional reviewers; no production entry is promoted.；覆盖 publication_cannot_skip_independence_review_or_negative_cases、supersedes_cycles_and_wrong_pins_are_rejected、registry_updates_preserve_history_and_deprecation_grace、migration_does_not_infer_equivalence_or_reuse_evidence、ambiguous_and_draft_successors_cannot_trigger_migration 等 7 个入口 | 公共测试 |
| `rap/tests/test_cleanup_lifecycle.py` | 回归测试：Public operation delivery, read-only shutdown and failed cleanup admission.；覆盖 operation_finishing_during_delivery_still_emits_terminal_snapshot、read_only_discovery_has_no_writers_and_shutdown_does_not_stop、native_cleanup_failure_blocks_next_action | 公共测试 |
| `rap/tests/test_client.py` | 回归测试：The public SDK has exactly three methods; single operations are one-item streams.；覆盖 only_three_public_client_operations、single_and_continuous_operations_share_the_same_client_methods | 公共测试 |
| `rap/tests/test_conformance.py` | 回归测试：Actual gRPC suite execution and negative tests of the report trust boundary.；覆盖 live_suite_passes_only_complete_cases_and_imports_exact_artifact、corrupt_image_is_failed_not_skipped_and_cannot_create_current_evidence、report_tampering_cannot_be_imported_as_a_pass、same_runner_checks_distinct_bounded_skew_contract_without_requiring_equal_times、saved_report_is_loaded_at_server_start_without_changing_binding 等 6 个入口 | 公共测试 |
| `rap/tests/test_contract_tool.py` | 回归测试：Exercise the public offline CLI with saved protobuf descriptions and pins.；覆盖 check_recomputes_unverified_status_and_rejects_modified_pin、check_cross_checks_resource_catalogue_against_self_consistent_capability、plan_never_modifies_inputs_or_authorizes_execution、cli_history_removal_and_malformed_registry_fail_closed、missing_or_conflicting_contract_bodies_cannot_produce_plan | 公共测试 |
| `rap/tests/test_debug.py` | 回归测试：Real HTTP → gRPC tests; only synthetic hardware is driven.；覆盖 discover_read_write_management_and_binary、live_feedback_cancel_original_write_and_watch_cleanup、continuous_read_keeps_streaming_past_retention_limit、http_rejects_invalid_fields_and_cross_origin_writes | 公共测试 |
| `rap/tests/test_declarations.py` | 回归测试：；覆盖 bad_declarations_rejected_at_registration、contract_fingerprint_is_stable_and_pins_binding_changes、registration_snapshots_adapter_declarations、resource_overlap_rejected_without_backend_validation_and_disjoint_batch_works、pin_cannot_change_within_stream_or_on_request_id_replay | 公共测试 |
| `rap/tests/test_devices.py` | 回归测试：Explicit topology, capability ownership and Describe filtering over real gRPC.；覆盖 invalid_tree_prevents_runtime_start、capabilities_require_a_real_device_and_tree_is_mandatory、parent_order_and_identifier_spelling_do_not_define_tree、describe_always_returns_complete_tree_with_exact_capability_filters、multiple_roots_are_valid_and_orphan_cycles_are_rejected 等 6 个入口 | 公共测试 |
| `rap/tests/test_dynamic_channels.py` | 回归测试：Common dynamic Channel snapshot hook; no native/WHEP acceptance is claimed.；覆盖 without_hook_static_channels_are_unchanged、none_snapshot_preserves_static_channels_and_calls_once_per_describe、ready_to_unready_changes_each_describe_without_response_mutation_leaks、empty_mapping_withdraws_managed_keys_without_error、target_filtered_describe_still_invokes_hook_once 等 9 个入口 | 公共测试 |
| `rap/tests/test_env.py` | 回归测试：；覆盖 hardware_env_is_explicitly_unimplemented、env_reset_idempotency_and_read_only_score、reset_excludes_motion_and_other_resets_but_survives_disconnect、reset_during_motion_rejected、all_env_methods_without_backend_are_unimplemented 等 11 个入口 | 公共测试 |
| `rap/tests/test_execution_protocol.py` | 回归测试：；覆盖 typed_control_pause_resume_cancel_replay_and_distinct_subject、control_waits_for_peripheral_cleanup_and_releases_claims、operation_read_rejects_mixed_device_semantics、control_requires_single_half_closed_message_and_no_device_targets、read_only_blocks_protocol_control_before_backend | 公共测试 |
| `rap/tests/test_io.py` | 回归测试：；覆盖 exactly_three_rpcs_and_old_paths_are_absent、audio_binary_roundtrip_and_native_motion_can_run_concurrently、bad_audio_rejected_before_consumption、cancel_waits_for_cleanup_and_resource_conflicts_do_not_stop_owner、resource_stream_requires_cleanup_handler 等 9 个入口 | 公共测试 |
| `rap/tests/test_map_catalog.py` | 回归测试：The machine directory preserves source contracts and cannot execute requests.；覆盖 catalog_has_complete_declared_coverage_and_distinct_schemas、catalog_http_is_not_a_callable_device | 公共测试 |
| `rap/tests/test_media_config.py` | 回归测试：Direct regression for the public WHEP config loader.  These tests read local JSON files only. They do not start MediaMTX, ffmpeg, a publisher, a network probe or a browser, and they are not video acceptance.；覆盖 absent_or_empty_environment_is_unconfigured、disabled_json_is_unconfigured_without_validation、default_environment_path_is_used、path_argument_wins_over_environment、valid_config_matches_actual_constructor_without_starting_publisher 等 24 个入口 | 公共测试 |
| `rap/tests/test_media_whep.py` | 回归测试：Direct development regression for the shared cached-JPEG WHEP bridge.  These tests use fake processes/API payloads by default. They do not start MediaMTX, open a network socket, or establish browser/native acceptance. One optional test runs a local CPU ffmpeg encoder against a real acquired JPEG selected by ``RAP_WHEP_REAL_JPEG``; it is skipped unless explicitly requested.；覆盖 ffmpeg_command_is_cpu_libx264_jpeg_pipe_to_tcp_rtsp、keyframe_recovery_budget_is_bounded、actual_encoder_emits_recovery_frames_within_x2real_budget、configuration_validation_rejects_unsafe_ids_and_urls、jpeg_validation_preserves_capture_metadata_on_repeated_idle_frame 等 22 个入口 | 公共测试 |
| `rap/tests/test_native_readonly.py` | 回归测试：The shared native verifier takes a factory; only offline Mock data is used.；覆盖 backend_factory_is_read_only_and_does_not_stop_actuators、unreadable_declared_source_fails_and_preserves_report | 公共测试 |
| `rap/tests/test_nodes.py` | 回归测试：HTTP device URLs use the same RAP runtime, validation and idempotency as gRPC.；覆盖 all_nodes_have_urls_and_structure_never_invents_capabilities、node_read_control_validation_and_deduplication、tree_paths_use_explicit_parents_and_escape_identifiers | 公共测试 |
| `rap/tests/test_onboarding_archive.py` | 回归测试：Archive parents and no-overwrite checks with one live loopback Mock service.；覆盖 archive_uses_explicit_declared_backend_when_present、archive_describe_feeds_contracts_and_preflight_green、no_backend_description_succeeds_without_optional_adapter_flag、optional_adapter_flag_rejects_missing_backend_instead_of_guessing | 公共测试 |
| `rap/tests/test_onboarding_tools.py` | 回归测试：Focused declaration-only tests for new preflight and Describe archiving tools.；覆盖 green_desktop_units_only_in_definition_and_top_level_pins、red_when_expected_field_is_missing_everywhere、red_on_contract_and_on_binding_digest_mismatch、device_and_definition_each_compared_but_not_both_required、red_when_service_is_not_healthy_or_read_only 等 10 个入口 | 公共测试 |
| `rap/tests/test_operation_lifecycle.py` | 回归测试：Current v3 contract, lifecycle and snapshot subscription regressions.；覆盖 v3_surface_and_single_status_frame、watch_initial_snapshot_dedup_busy_and_terminal_action、status_filter_does_not_hide_global_health_and_action_lookup_is_independent、operation_watch_limits_subscriptions、stop_failure_is_reported_and_latched_until_recovery 等 11 个入口 | 公共测试 |
| `rap/tests/test_public_model.py` | 回归测试：Contract identity and meaningful failure modes, over the actual v3 router.；覆盖 uri_collision_cannot_silently_change_units、native_reader_binding_identifies_backend_without_splitting_batch_handler、resources_are_not_forced_to_be_hardware_nodes、origin_identity_survives_route_and_display_parent_change | 公共测试 |
| `rap/tests/test_read_capacity.py` | 容量自动/显式配置、cgroup/affinity、CLI 与字节预算/查询保留的公共回归 | 公共测试 |
| `rap/tests/test_read_fanout.py` | 超过16并发、同源/单次合并、慢接收真实gRPC、独立频率/新鲜度和reset排空回归 | 公共测试 |
| `rap/tests/test_repository_layout.py` | 回归测试：Directory ownership and exhaustive documentation, including failing fixtures.；覆盖 checkout_has_complete_current_file_index、archive_index_accepts_complete_responsibilities_and_ignores_generated_files、missing_stale_and_duplicate_index_entries_are_detected、backend_configuration_and_tools_cannot_return_to_shared_roots | 公共测试 |
| `rap/tests/test_robot_management.py` | 回归测试：No runtime node: robot operations and peer environment, live Describe health.；覆盖 peer_roots_and_removed_runtime_paths、describe_global_health_survives_filters_and_reports_peripheral_cleanup_failure | 公共测试 |
| `rap/tests/test_runtime.py` | 回归测试：；覆盖 invalid_read_targets_are_rejected_before_adapter、state_wire_has_no_legacy_selection_fields、state_batch_rejects_skew_and_wrong_target_identity、single_chunk_and_idempotency、ordered_chunks_half_close_and_progress 等 28 个入口 | 公共测试 |
| `rap/tests/test_spatial.py` | 回归测试：Transform direction, invalid calibration and timestamped dynamic sources.；覆盖 matrix_pose_roundtrip_including_half_turns、reject_nonrigid_matrices、multihop_and_reverse_transform_with_noncommuting_rotations、dynamic_edges_read_once_and_require_declared_read_source | 公共测试 |
| `rap/tests/test_verification.py` | 回归测试：；覆盖 evidence_is_current_only_within_its_exact_scope_and_time_window、empty_skipped_unbounded_or_unobservable_reports_cannot_pass、same_implementation_on_another_robot_cannot_reuse_evidence、newer_failure_and_equal_time_conflicts_override_passes、undeclared_suite_does_not_become_conformant_from_a_report 等 6 个入口 | 公共测试 |
| `rap/tests/test_write_failure_terminal.py` | 回归测试：Actual loopback gRPC failures retain a terminal before non-OK trailers.；覆盖 schema_rejection_has_explicit_admission_terminal、provider_failure_emits_terminal_after_cleanup | 公共测试 |
| `rap/verification.py` | 本地验证报告的来源、绑定、suite 与有效期适用性检查 | 公共 |
| `tools/README.md` | 公共维护命令索引与能力/测试范围 | 公共 |
| `tools/README.zh.md` | 对应 README 的中文入口和操作导航 | 公共维护命令索引与能力/测试范围 |
| `tools/benchmark_read_fanout.py` | 本机loopback合成负载下共享/独立读取、CPU/延迟/缓冲对比；不连接硬件 | 公共工具 |
| `tools/build_map_catalog.py` | 从精确旧版归档及已保存 v3 声明导出历史 MAP 目录 | 公共 |
| `tools/check_repository_layout.py` | 离线检查完整文件职责索引、重复/缺失项与公共/后端/测试目录归属；不连接设备 | 公共 |
| `tools/describe_snapshot.py` | 仅 Describe 导出原始 protobuf JSON 与 SHA256 清单；拒绝覆盖 | 公共 |
| `tools/generate_proto.py` | 从唯一 RAP proto 重建 package-qualified Python 消息与 gRPC 代码 | 公共 |
| `tools/inspect_declarations.py` | 查看在线能力或明确的 Mock 示例；不发送动作 | 公共 |
| `tools/policy_config_template.py` | 按现有契约生成不可直接执行的 policy 标定模板 | 公共 |
| `tools/portable_dual_arm_policy.py` | 仅依赖固定公共契约的跨后端 policy 示例；显式 execute 才写入 | 公共 |
| `tools/preflight_readonly.py` | 离线比较已归档 Describe 与明确的实例/能力/单位预期 | 公共 |
| `tools/verify_debug.py` | 验证 Test Tool HTTP 到 RAP 的发现及只读调用 | 公共 |
<!-- file-index:end -->
