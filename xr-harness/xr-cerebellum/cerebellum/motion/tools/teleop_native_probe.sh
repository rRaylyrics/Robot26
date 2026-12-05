#!/usr/bin/env bash
# teleop_native_probe.sh —— 厂商原生遥操通路只读指纹探针（改造方案阶段 0）
#
# 纪律（必须遵守）：
#   1. **只读**：只做 list / info / hz / logs / service call(只读查询)，绝不发布话题、
#      绝不调用任何会动机械臂的服务（不 start/stop 任务、不切模式、不动 enable_control）。
#   2. 不修改任何厂商配置，不重启任何容器。
#   3. 采集窗口内请**现场保持厂商 webUI「遥操模式」**、机械臂悬空。
#
# 用法：
#   bash teleop_native_probe.sh --out /tmp/teleop-probe-$(date +%Y%m%d-%H%M%S)
#   bash teleop_native_probe.sh --docker ros-probe-container --out /tmp/teleop-probe
#   bash teleop_native_probe.sh --docker xr-cerebellum --setup /opt/ros/humble/setup.bash
#
# 产物目录（回传这个目录即可）：
#   env.txt nodes.txt topics.txt services.txt node_*.txt topicinfo_*.txt
#   hz_*.txt taskinfo.txt controllers.txt SUMMARY.md
#
# 对应文档：cerebellum/docs/teleop-native-fingerprint.md §7（UNKNOWN 清单）

set -u

OUT_HOST=""
DOCKER=""
SETUP=""
HZ_SECONDS=10
CONTAINER_OUT=""

KEY_TOPICS=(
  "/master_left_arm/end_pose"
  "/master_right_arm/end_pose"
  "/master_left_gripper/joint_states"
  "/left_arm_cartesian_controller/pose_cmd"
  "/right_arm_cartesian_controller/pose_cmd"
  "/left_gripper_controller/commands"
)

die() { echo "[probe] $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_HOST="${2:-}"; shift 2 ;;
    --docker) DOCKER="${2:-}"; shift 2 ;;
    --setup) SETUP="${2:-}"; shift 2 ;;
    --hz-seconds) HZ_SECONDS="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) die "unknown arg: $1" ;;
  esac
done

STAMP="$(date +%Y%m%d-%H%M%S)"
[ -n "$OUT_HOST" ] || OUT_HOST="./teleop-probe-${STAMP}"

# docker 模式：容器内写到 /tmp，结束时 docker cp 回宿主
if [ -n "$DOCKER" ]; then
  CONTAINER_OUT="/tmp/teleop-probe-${STAMP}"
  OUT="$CONTAINER_OUT"
  RUN() { docker exec "$DOCKER" bash -lc "$1"; }
  command -v docker >/dev/null 2>&1 || die "docker 不在 PATH（或改用不加 --docker 的本机模式）"
else
  OUT="$OUT_HOST"
  RUN() { bash -lc "$1"; }
fi

# 每个远端命令前先 source 环境；找不到就靠 bash -lc 的 profile
PRE="set +e; for f in /opt/ros/*/setup.bash \"\$HOME\"/*/install/setup.bash /opt/*/install/setup.bash /work/install/setup.bash; do [ -f \"\$f\" ] && . \"\$f\" >/dev/null 2>&1; done; ${SETUP:+[ -f \"$SETUP\" ] && . \"$SETUP\" >/dev/null 2>&1;}"
r() { RUN "$PRE $1"; }
rc() { RUN "$PRE cd '$OUT' && $1"; }

echo "[probe] 输出目录: $OUT_HOST  (docker=${DOCKER:-本机})"
r "command -v ros2 >/dev/null 2>&1 || { echo NO_ROS2; exit 3; }" \
  || die "目标环境没有 ros2；请用 --docker <有 ROS 的容器> 或 --setup <setup.bash>"
r "mkdir -p '$OUT'" || die "无法创建输出目录 $OUT"

# ---- 1. 环境 ---------------------------------------------------------------
r "{ echo \"date: \$(date -Is)\"; echo \"host: \$(hostname)\"; uname -a; \
     echo; echo '--- ros2 ---'; ros2 --version 2>&1 | head -3; \
     echo; echo '--- ROS/RMW/DDS env ---'; printenv | grep -Ei 'ROS_|RMW_|CYCLONE|FASTRTPS|DOMAIN' | sort; \
     echo; echo '--- containers (if docker cli here) ---'; (docker ps --format '{{.Names}}\t{{.Image}}' 2>/dev/null | head -40) || true; \
   } > '$OUT/env.txt' 2>&1"

# ---- 2. 图概览 -------------------------------------------------------------
r "ros2 node list > '$OUT/nodes.txt' 2>&1"
r "ros2 topic list -t > '$OUT/topics.txt' 2>&1"
r "ros2 service list -t > '$OUT/services.txt' 2>&1"

for n in databridge teleoperation application realtime_controller_manager; do
  r "ros2 node info /$n > '$OUT/node_$n.txt' 2>&1"
done

# 动态发现：把话题表里与遥操相关的都纳入候选
r "grep -Ei 'arm|gripper|exo|master|databridge|controller' '$OUT/topics.txt' \
     | awk '{print \$1}' | sort -u > '$OUT/candidate_topics.txt' 2>/dev/null || true"

# ---- 3. 话题详情（发布者数量 = U1 的判定依据） ----------------------------
r "for t in \$({ cat '$OUT/candidate_topics.txt' 2>/dev/null; printf '%s\n' \
      /master_left_arm/end_pose /master_right_arm/end_pose \
      /master_left_gripper/joint_states /master_right_gripper/joint_states \
      /left_arm_cartesian_controller/pose_cmd /right_arm_cartesian_controller/pose_cmd \
      /left_gripper_controller/commands /right_gripper_controller/commands \
      /databridge/enable_control /application/request/get_current_task_info \
      /camera1/usb_cam1/image_raw/image_compressed \
      /camera3/usb_cam3/image_raw/image_compressed \
      /camera_head_front/color/image_raw/compressed \
      /camera_head_front/depth/image_raw/compressedDepth; } | sort -u); do \
     s=\$(echo \"\$t\" | tr '/: ' '___'); \
     { echo \"### \$t\"; ros2 topic info -v \"\$t\" 2>&1; echo; } >> '$OUT/topicinfo_all.txt'; \
   done"

# ---- 4. 频率（关键话题串行，避免互相干扰；尽量短） ------------------------
echo "[probe] 采频率：${#KEY_TOPICS[@]} 条 × ${HZ_SECONDS}s（请保持遥操模式）"
for t in "${KEY_TOPICS[@]}"; do
  s="$(echo "$t" | tr '/: ' '___')"
  r "timeout $((HZ_SECONDS + 3)) ros2 topic hz '$t' > '$OUT/hz_${s}.txt' 2>&1; \
     echo \"--- \$?\"; timeout 3 ros2 topic info '$t' >> '$OUT/hz_${s}.txt' 2>&1"
done
# 发现到的 R5/exo 类话题也顺手采一次（若存在）
r "grep -Ei 'R5|exo' '$OUT/candidate_topics.txt' 2>/dev/null | sort -u | head -6 | while read -r t; do \
     s=\$(echo \"\$t\" | tr '/: ' '___'); \
     timeout $((HZ_SECONDS + 3)) ros2 topic hz \"\$t\" > '$OUT/hz_${s}.txt' 2>&1; \
   done"

# ---- 5. 任务信息（U2：实际 tele_mode） ------------------------------------
r "{ echo '### /application/request/get_current_task_info'; \
     timeout 8 ros2 service call /application/request/get_current_task_info \
       protocol/srv/GetCurrentTaskInfo '{}' 2>&1; \
     echo; echo '### 备选：按类型反查服务'; \
     ros2 service list -t 2>/dev/null | grep -i task; \
   } > '$OUT/taskinfo.txt' 2>&1"

# ---- 6. 控制器（U8） -------------------------------------------------------
r "{ echo '### list_controllers'; timeout 10 ros2 control list_controllers 2>&1; \
     echo; echo '### list_hardware_interfaces'; timeout 10 ros2 control list_hardware_interfaces 2>&1; \
   } > '$OUT/controllers.txt' 2>&1"

# ---- 8. 摘要骨架（现场把结论填进去） -------------------------------------
r "cat > '$OUT/SUMMARY.md' <<'EOF'
# 厂商原生遥操指纹采集（探针自动生成骨架）

- 采集时间：
- 采集环境（容器/主机）：
- 是否处于厂商 webUI 遥操模式：是 / 否
- 操作员：

## 必填结论（对应 docs/teleop-native-fingerprint.md §7）

| # | 项 | 结论 | 证据文件 |
|---|---|---|---|
| U1 | 从臂指令话题字面量 + 接管时 pose_cmd 的发布者数量 |  | topicinfo_all.txt / topics.txt |
| U2 | 遥操模式实际 tele_mode（1 关节 / 2 末端位姿） |  | taskinfo.txt |
| U3 | 主臂 end_pose 实际频率 |  | hz_master_*_end_pose.txt |
| U4 | 从臂指令频率 + 重复帧比例 |  | hz_*pose_cmd*.txt |
| U5 | 夹爪映射曲线 |  | （需另跑扫掠） |
| U6 | 从臂指令话题 QoS / 订阅者 |  | topicinfo_all.txt |
| U8 | 模式 13 下生效的控制器 |  | controllers.txt |

## 决策

- D1（U1）：输出话题与 /left_arm_cartesian_controller/pose_cmd 是否同一条 → 是/否
- D2（U2）：tele_mode = 1（关节域）还是 2（末端域）
- D3（U4）：是否观察到看门狗双发
EOF"

# ---- 9. 回传 --------------------------------------------------------------
echo "[probe] 打包"
r "tar -C '$(dirname "$OUT")' -czf '${OUT}.tar.gz' '$(basename "$OUT")' 2>/dev/null; ls -la '${OUT}.tar.gz' 2>/dev/null"

if [ -n "$DOCKER" ]; then
  mkdir -p "$OUT_HOST"
  docker cp "$DOCKER:${OUT}." "$OUT_HOST/" >/dev/null 2>&1 \
    && echo "[probe] 已复制到 $OUT_HOST" \
    || echo "[probe] docker cp 失败，请手工 docker cp $DOCKER:$OUT $OUT_HOST"
fi

echo "[probe] 完成。产物：$OUT_HOST"
echo "[probe] 请把该目录（或其中的主题/频率/任务信息文件）回传，用于填满指纹文档 §7。"
