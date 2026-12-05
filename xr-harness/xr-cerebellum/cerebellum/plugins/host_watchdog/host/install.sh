#!/usr/bin/env bash
# install.sh —— 安装/升级 XR Harness 宿主看门狗与取证设施（需要 root）。
#
# 幂等：可反复执行。内容：
#   1. 把 host_watchdog/*.py 安装到 /opt/xr-harness/host_watchdog/
#   2. 安装 xr-harness-watchdog.service（常驻）+ xr-crash-collector.service/timer
#   3. 落 journald 持久化 drop-in 与 logrotate 规则
#
# 目标机形态与本机开发形态都可用；由 xr-harness 元仓的 deploy/xr-harness-deploy.sh（1b 步）调用，也可单跑：
#   sudo bash xr-cerebellum/cerebellum/plugins/host_watchdog/host/install.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST=/opt/xr-harness/host_watchdog
mkdir -p "$DEST" /var/log/xr-harness/watchdog /var/log/xr-harness/incident /var/log/xr-harness/crash
install -m 0644 "$HERE/xr-harness-watchdog.py" "$DEST/"
install -m 0644 "$HERE/xr-crash-collector.py" "$DEST/"
install -m 0644 "$HERE/README.md" "$DEST/" 2>/dev/null || true

install -m 0644 "$HERE/xr-harness-watchdog.service" /etc/systemd/system/
install -m 0644 "$HERE/xr-crash-collector.service" /etc/systemd/system/
install -m 0644 "$HERE/xr-crash-collector.timer" /etc/systemd/system/
install -d /etc/systemd/journald.conf.d
install -m 0644 "$HERE/journald-xr-harness.conf" /etc/systemd/journald.conf.d/xr-harness.conf
install -m 0644 "$HERE/logrotate-xr-harness" /etc/logrotate.d/xr-harness

systemctl daemon-reload
# enable 保证开机自启；restart（不是 --now）保证**升级到新脚本后真的换了进程**——
# 2026-09-15 实测：只 enable --now 时已在跑的服务不会被重启，dmesg 修复后的脚本
# 迟迟不生效。
systemctl enable xr-harness-watchdog.service
systemctl restart xr-harness-watchdog.service
systemctl enable xr-crash-collector.timer
systemctl restart xr-crash-collector.timer
systemctl restart systemd-journald

echo "[xr-harness-watchdog] installed:"
systemctl --no-pager --no-legend status xr-harness-watchdog.service | head -3 || true
echo "  logs: /var/log/xr-harness/  (watchdog/ incident/ crash/)"
